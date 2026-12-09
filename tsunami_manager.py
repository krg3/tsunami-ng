"""Shared browsing, connections, and transfers for the Tsunami file managers."""
import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
from threading import Event

from tsunami_profiles import Connection, ServerProfiles, parse_port
from tsunami_ssh import RemoteSession, run_client, transfer_name


LOG_TIMESTAMP = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [+-]\d{4})  (.*)$")


@dataclass(frozen=True)
class LogLine:
    timestamp: str
    message: str
    detail: bool = False

    @property
    def text(self):
        indent = "    " if self.detail else ""
        return f"{self.timestamp}  {indent}{self.message}"


def local_timestamp():
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def read_history(path, limit):
    with path.open("rb") as history:
        start = max(0, history.seek(0, os.SEEK_END) - 65536)
        if start:
            history.seek(start - 1)
            if history.read(1) != b"\n":
                history.readline()
        else:
            history.seek(0)
        tail = os.fsdecode(history.read())
    lines = deque(maxlen=limit)
    timestamp = ""
    for line in tail.splitlines():
        match = LOG_TIMESTAMP.fullmatch(line)
        if match:
            timestamp, message = match.groups()
            detail = message.startswith("    ")
            lines.append(LogLine(timestamp, message[4:] if detail else message, detail))
        elif timestamp and line.startswith("    "):
            # Old diagnostics inherited the timestamp of their parent entry.
            lines.append(LogLine(timestamp, line[4:], detail=True))
    return lines


@dataclass(frozen=True)
class FileEntry:
    name: str
    size: int
    directory: bool = False


# Transfer priorities from lowest to highest; a Transfer stores an index into this.
PRIORITIES = ("Lowest", "Low", "Normal", "High", "Highest")
NORMAL_PRIORITY = PRIORITIES.index("Normal")


@dataclass
class Transfer:
    direction: str
    entry: FileEntry
    local: Path
    remote: str
    status: str = "Queued"
    priority: int = NORMAL_PRIORITY

    @property
    def priority_name(self):
        return PRIORITIES[self.priority]

    @property
    def destination(self):
        return str(self.local) if self.direction == "Get" else self.remote


@dataclass
class Pane:
    entries: list
    selected: int = 0
    offset: int = 0

    def replace(self, entries):
        previous = self.current
        self.entries = entries
        self.selected = next(
            (i for i, entry in enumerate(entries) if previous and entry.name == previous.name),
            0,
        )
        self.offset = 0

    @property
    def current(self):
        return self.entries[self.selected] if self.entries else None

    def move(self, amount):
        self.selected = min(max(0, self.selected + amount), max(0, len(self.entries) - 1))


def check_new_name(name):
    if not name or name in (".", "..") or "/" in name or "\0" in name:
        raise ValueError(f"Not a usable name: {name!r}")
    return name


def file_size(size):
    unit = "B"
    value = size
    for next_unit in ("KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        if value < 1024:
            break
        value /= 1024
        unit = next_unit
    return f"{value} {unit}" if unit == "B" else f"{value:.1f} {unit}"


def printable(text):
    return "".join(character if character.isprintable() else "?" for character in str(text))


def client_environment(secret):
    return {**os.environ, "TSUNAMI_NG_PASSPHRASE": secret} if secret else None


def read_shared_files(client, host, port, cancel, secret="", timeout=15):
    output, _ = run_client([client, "--list-files", host, str(port)], cancel,
                           timeout=timeout, env=client_environment(secret))
    fields = output.split(b"\0")
    if fields.pop() or len(fields) % 2:
        raise ValueError("Invalid shared file listing")
    entries = [FileEntry(os.fsdecode(name), int(size))
               for name, size in zip(fields[::2], fields[1::2])]
    return sorted(entries, key=lambda entry: (entry.name.casefold(), entry.name))


def download_file(client, job, session, host, port, cancel):
    def probe(address, tcp_port, secret):
        # The probe makes several round trips through SSH forwarding, so allow for slow links.
        # Cancel still stops it at once.
        run_client([client, "--probe", address, str(tcp_port)], cancel,
                   timeout=10, env=client_environment(secret))

    if os.path.lexists(job.local):
        raise FileExistsError(f"Destination already exists: {job.local}")
    sender = (session.sender(PurePosixPath(job.remote), cancel, probe) if session
              else nullcontext((host, port, job.remote, "")))
    with tempfile.TemporaryDirectory(prefix=".tsunami-ng-", dir=job.local.parent) as staging:
        with sender as (address, tcp_port, request, secret):
            env = client_environment(secret)
            if session:
                # The remote server runs with --punch; the client must punch to match.
                env = {**(env or os.environ), "TSUNAMI_NG_PUNCH_HOST": session.host}
            try:
                output, diagnostics = run_client(
                    [client, "--download-file", address, str(tcp_port), request, "download"],
                    cancel, cwd=staging, env=env,
                )
            except RuntimeError as error:
                if session and "No Tsunami UDP packets received" in str(error):
                    raise RuntimeError(
                        f"Tsunami connected through SSH, but no UDP data reached this client.\n{error}"
                    ) from error
                raise
        if cancel.is_set():
            raise RuntimeError("Cancelled")
        received = Path(staging) / "download"
        if received.stat().st_size != job.entry.size:
            raise OSError("Downloaded size differs from the queued size. Refresh and try again.")
        os.link(received, job.local)
    return "\n".join(filter(None, (os.fsdecode(output).strip(), diagnostics)))


class FileManager:
    askpass = None

    def __init__(self, client, config_dir, local_server, server_binary, client_binary, direct):
        self.client = client
        self.local_server = local_server
        self.server_binary = server_binary
        self.client_binary = client_binary
        self.direct = direct
        self.managed = None
        self.starting = False
        self.remote_directory = "."
        self.remote_entries = []
        self.refresh_needed = False
        self.config_path = config_dir / "tsunami-ng.conf"
        self.profiles = ServerProfiles(config_dir)
        self.log_path = config_dir / "tsunami-ng.log"
        self.messages = deque(maxlen=250)
        self.local = Pane([])
        self.remote = Pane([])
        self.queue = []
        self.cancel = Event()
        self.browse_cancel = Event()
        self.browse_task = None
        self.browse_action = None
        self.transfer_task = None
        self.active_transfer = None
        self.queue_running = True
        self.host = ""
        self.username = ""
        self.ssh_port = None
        self.port = 46224
        self.local_dir = Path.cwd()
        self.show_hidden = False
        self.show_folders = True
        self.remote_status = "Disconnected"
        self.theme = "classic"
        self.config_dirty = not self.config_path.exists()
        try:
            self.messages.extend(read_history(self.log_path, self.messages.maxlen))
        except FileNotFoundError:
            pass
        except OSError as error:
            self.messages.append(LogLine(local_timestamp(), f"Could not read history: {error}"))
        self.read_config()

    def read_config(self):
        config = ConfigParser(interpolation=None)
        try:
            with self.config_path.open(encoding="utf-8", errors="surrogateescape") as stream:
                config.read_file(stream)
            self.remote_directory = config.get("connection", "remote_directory", fallback=".")
            self.port = parse_port(config.get("connection", "port", fallback="46224"), "Tsunami port")
            host = config.get("connection", "host", fallback="")
            if host:
                connection = Connection.from_fields(
                    host, config.get("connection", "username", fallback=""),
                    config.get("connection", "ssh_port", fallback=""))
                self.host, self.username, self.ssh_port = connection.host, connection.username, connection.ssh_port
            self.show_hidden = config.getboolean("panes", "show_hidden", fallback=False)
            self.show_folders = config.getboolean("panes", "show_folders", fallback=True)
            theme = config.get("appearance", "theme", fallback="classic").strip().lower()
            if theme in ("classic", "solarized", "dracula"):
                self.theme = theme
            else:
                self.log(f"Unknown theme {theme!r}. Using Classic.")
            directory = Path(config.get("panes", "local_directory", fallback=str(Path.cwd())))
            if directory.is_dir():
                self.local_dir = directory.resolve()
        except FileNotFoundError:
            pass
        except (OSError, ValueError, ConfigParser.Error) as error:
            self.log(f"Config error: {error}")

    def save_config(self):
        if not self.config_dirty:
            return
        config = ConfigParser(interpolation=None)
        config["connection"] = {"host": self.host, "port": str(self.port),
                                "username": self.username, "ssh_port": str(self.ssh_port or ""),
                                "remote_directory": self.remote_directory}
        config["panes"] = {"local_directory": str(self.local_dir), "show_hidden": str(self.show_hidden),
                           "show_folders": str(self.show_folders)}
        config["appearance"] = {"theme": self.theme}
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", errors="surrogateescape",
                                             dir=self.config_path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                config.write(stream)
            temporary.replace(self.config_path)
            self.config_dirty = False
        except (OSError, UnicodeError) as error:
            self.log(f"Could not save preferences: {error}")
        finally:
            if temporary:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as error:
                    self.log(f"Could not remove temporary preferences: {error}")

    def log(self, message, details=""):
        timestamp = local_timestamp()
        records = [LogLine(timestamp, printable(message))]
        records.extend(LogLine(timestamp, printable(line), detail=True) for line in details.splitlines())
        self.messages.extend(records)
        try:
            fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8", errors="backslashreplace") as stream:
                stream.write("".join(record.text + "\n" for record in records))
        except OSError as error:
            self.messages.append(LogLine(local_timestamp(), f"Could not write history: {error}"))

    def scan_local(self, directory):
        try:
            with os.scandir(directory) as contents:
                entries = []
                for item in contents:
                    if not self.show_hidden and item.name.startswith("."):
                        continue
                    try:
                        info = item.stat()
                    except OSError:
                        continue
                    if stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode):
                        entries.append(FileEntry(item.name, info.st_size, stat.S_ISDIR(info.st_mode)))
        except OSError as error:
            self.log(f"Could not read {directory}: {error}")
            return
        entries.sort(key=lambda entry: (not entry.directory, entry.name.casefold(), entry.name))
        if directory.parent != directory:
            entries.insert(0, FileEntry("..", 0, True))
        if directory != self.local_dir:
            self.local = Pane([])
            self.config_dirty = True
        self.local_dir = directory
        self.local.replace(entries)

    def list_remote(self, directory=None):
        if self.browse_task or not self.host:
            return
        self.browse_cancel.clear()
        self.remote_status = self.remote_caption() + " (loading)"
        if self.direct:
            self.browse_task = self.browser.submit(read_shared_files, self.client, self.host,
                                                   self.port, self.browse_cancel)
        elif self.managed:
            self.browse_task = self.browser.submit(self.managed.list,
                                                   directory or self.remote_directory,
                                                   self.browse_cancel)
        else:
            self.begin_connection()

    @property
    def busy(self):
        return (self.browse_task is not None or self.transfer_task is not None
                or any(job.status == "Queued" for job in self.queue))

    def start(self):
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.browser = ThreadPoolExecutor(max_workers=1)
        self.scan_local(self.local_dir)
        if self.direct:
            self.list_remote()

    def close(self):
        self.cancel.set()
        self.browse_cancel.set()
        self.worker.shutdown(wait=True)
        self.browser.shutdown(wait=True)
        for job in self.queue:
            if job.status == "Queued":
                job.status = "Cancelled"
                self.log(f"Cancelled queued file {job.entry.name}")
        self.poll_tasks(start_next=False)
        self.stop_remote()
        self.save_config()

    @property
    def ssh_target(self):
        return f"{self.username}@{self.host}" if self.username else self.host

    def connect_to(self, host, port, directory=None, *, username="", ssh_port=None):
        try:
            connection = Connection.from_fields(host, username, ssh_port, port,
                                                directory if directory is not None else self.remote_directory,
                                                direct=self.direct)
        except ValueError as error:
            self.log(str(error))
            return
        self.connect_server(connection)

    def connect_server(self, connection):
        if self.busy:
            self.log("Wait for transfers and browsing to finish before changing the connection")
            return
        self.stop_remote()
        self.host, self.port = connection.host, connection.tsunami_port
        if not self.direct:
            self.username, self.ssh_port = connection.username, connection.ssh_port
            self.remote_directory = connection.remote_directory
        self.remote.replace([])
        self.remote_entries = []
        self.refresh_needed = False
        self.config_dirty = True
        self.save_config()
        self.begin_connection()

    def begin_connection(self):
        if self.direct:
            self.list_remote()
            return
        target = self.ssh_target
        self.remote_status = f"{target} (SSH login)"
        self.browse_cancel.clear()
        try:
            self.managed = RemoteSession(target, self.port, self.server_binary, self.client_binary,
                                         ssh_port=self.ssh_port)
            if not self.askpass:
                self.authenticate_terminal()
        except (OSError, subprocess.CalledProcessError) as error:
            self.stop_remote()
            self.remote_status = f"{target} (SSH login failed)"
            self.log(f"SSH login to {target} failed: {error}")
            return

        self.starting = True
        if self.askpass:
            self.browse_task = self.browser.submit(self.connect_graphical)
        else:
            self.remote_status = f"{target} (opening SFTP directory)"
            self.browse_task = self.browser.submit(self.managed.connect, self.remote_directory,
                                                   self.browse_cancel)

    def authenticate_terminal(self):
        self.managed.authenticate()

    def connect_graphical(self):
        self.managed.authenticate(self.browse_cancel, self.askpass)
        return self.managed.connect(self.remote_directory, self.browse_cancel)

    def refresh(self):
        self.scan_local(self.local_dir)
        self.list_remote()

    def toggle_hidden(self):
        self.show_hidden = not self.show_hidden
        self.config_dirty = True
        self.scan_local(self.local_dir)
        if self.managed and not self.starting:
            self.show_remote_entries()

    def cancel_operation(self):
        if self.transfer_task:
            self.cancel.set()
        elif self.browse_task:
            self.browse_cancel.set()

    def open_directory(self, remote, entry):
        if remote:
            if not self.managed or self.starting:
                return
            directory = PurePosixPath(self.remote_directory)
            target = directory.parent if entry.name == ".." else directory / entry.name
            self.list_remote(str(target))
        else:
            try:
                directory = (self.local_dir / entry.name).resolve()
            except (OSError, RuntimeError) as error:
                self.log(f"Could not open {entry.name}: {error}")
                return
            self.scan_local(directory)

    def can_change(self, remote):
        """Whether files in a pane can be renamed or folders made there."""
        return not remote or (not self.direct and self.managed is not None and not self.starting)

    def in_queue(self, remote, path):
        active = ("Queued", "Receiving", "Sending")
        return any(job.status in active and (str(job.remote) if remote else job.local) == path
                   for job in self.queue)

    def queued_within(self, remote, path):
        """Whether a waiting or running transfer uses path or anything inside it."""
        active = ("Queued", "Receiving", "Sending")
        for job in self.queue:
            if job.status not in active:
                continue
            if remote:
                if PurePosixPath(job.remote).is_relative_to(path):
                    return True
            elif Path(job.local).is_relative_to(path):
                return True
        return False

    def delete(self, remote, entries):
        entries = [entry for entry in entries if entry.name != ".."]
        if not entries:
            self.log("Select files or folders to delete")
            return
        if remote and not self.can_change(True):
            self.log("Connect over SSH before changing remote files")
            return
        base = PurePosixPath(self.remote_directory) if remote else self.local_dir
        busy = [entry.name for entry in entries if self.queued_within(remote, base / entry.name)]
        if busy:
            self.log(f"Cannot delete while waiting to transfer: {', '.join(busy)}")
            return
        names = entries[0].name if len(entries) == 1 else f"{len(entries)} items"
        if remote:
            items = [(str(base / entry.name), entry.directory) for entry in entries]
            self.remote_change(f"Could not delete {names}", f"Deleted {names} from {base}",
                               self.managed.delete, items)
            return
        deleted = 0
        for entry in entries:
            path = base / entry.name
            try:
                # Never follow a link: delete the link itself, not what it points to.
                if entry.directory and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                deleted += 1
            except OSError as error:
                self.log(f"Could not delete {path}: {error.strerror or error}")
        if deleted:
            self.log(f"Deleted {entries[0].name if deleted == len(entries) == 1 else f'{deleted} items'}"
                     f" from {base}")
        self.scan_local(self.local_dir)

    def remote_change(self, failure, success, operation, *arguments):
        if not self.can_change(True):
            self.log("Connect over SSH before changing remote files")
            return
        if self.browse_task:
            self.log("Wait for the remote listing to finish")
            return
        self.browse_cancel.clear()
        self.browse_action = (failure, success)
        self.remote_status = self.remote_caption() + " (working)"
        self.browse_task = self.browser.submit(operation, *arguments, self.remote_directory,
                                               self.browse_cancel)

    def make_directory(self, remote, name):
        try:
            check_new_name(name)
        except ValueError as error:
            self.log(str(error))
            return
        if remote:
            path = str(PurePosixPath(self.remote_directory) / name)
            self.remote_change(f"Could not create folder {path}", f"Created folder {path}",
                               self.managed.make_directory, path)
            return
        path = self.local_dir / name
        try:
            path.mkdir()
        except OSError as error:
            self.log(f"Could not create folder {path}: {error.strerror or error}")
            return
        self.log(f"Created folder {path}")
        self.scan_local(self.local_dir)

    def rename(self, remote, entry, name):
        if entry is None or entry.name == "..":
            self.log("Select a file or folder to rename")
            return
        try:
            check_new_name(name)
        except ValueError as error:
            self.log(str(error))
            return
        if name == entry.name:
            return
        if remote:
            if not self.can_change(True):
                self.log("Connect over SSH before changing remote files")
                return
            directory = PurePosixPath(self.remote_directory)
            source, target = str(directory / entry.name), str(directory / name)
        else:
            source, target = self.local_dir / entry.name, self.local_dir / name
        if self.in_queue(remote, source):
            self.log(f"{entry.name} is waiting to transfer and cannot be renamed now")
            return
        if remote:
            # SFTP v3 refuses to replace an existing target.
            self.remote_change(f"Could not rename {entry.name}", f"Renamed {entry.name} to {name}",
                               self.managed.rename, source, target)
            return
        if os.path.lexists(target):
            self.log(f"Could not rename {entry.name}: {name} already exists")
            return
        try:
            os.rename(source, target)
        except OSError as error:
            self.log(f"Could not rename {entry.name}: {error.strerror or error}")
            return
        self.log(f"Renamed {entry.name} to {name}")
        self.scan_local(self.local_dir)

    def stop_remote(self):
        if not self.managed:
            return
        managed, self.managed = self.managed, None
        try:
            managed.close()
        except (OSError, RuntimeError) as error:
            self.log(f"Could not close SSH session to {managed.target}: {error}")

    def remote_caption(self):
        if self.direct:
            return f"{self.host}:{self.port}"
        return f"{self.ssh_target}  {self.remote_directory}"

    def show_remote_entries(self):
        entries = [entry for entry in self.remote_entries
                   if self.show_hidden or not entry.name.startswith(".")]
        if self.remote_directory != "/":
            entries.insert(0, FileEntry("..", 0, True))
        self.remote.replace(entries)

    def finish_browse(self):
        if not self.browse_task or not self.browse_task.done():
            return
        try:
            result = self.browse_task.result()
            if self.direct:
                self.remote.replace(result)
            else:
                directory, items = result
                if directory != self.remote_directory:
                    self.remote = Pane([])
                    self.remote_directory = directory
                    self.config_dirty = True
                self.remote_entries = sorted(
                    (FileEntry(*item) for item in items),
                    key=lambda entry: (not entry.directory, entry.name.casefold(), entry.name),
                )
                self.show_remote_entries()
            self.remote_status = self.remote_caption()
            if self.starting:
                self.log(f"Connected to {self.ssh_target} over SFTP")
            if self.browse_action:
                self.log(self.browse_action[1])
        except (OSError, ValueError, RuntimeError) as error:
            target = self.host if self.direct else self.ssh_target
            if self.browse_action:
                self.log(f"{self.browse_action[0]}: {error}")
                self.remote_status = self.remote_caption()
                # The change may have gone through before a later step failed.
                self.refresh_needed = True
            elif self.starting:
                self.log(f"Could not browse {target}: {error}")
                self.stop_remote()
                self.remote_status = f"{target} (connection failed)"
            else:
                self.log(f"Could not browse {target}: {error}")
                self.remote_status = self.remote_caption() + " (listing failed)"
        finally:
            self.browse_task = None
            self.browse_action = None
            self.starting = False

    def poll_tasks(self, start_next=True):
        self.finish_browse()
        if self.transfer_task and self.transfer_task.done():
            job = self.active_transfer
            try:
                details = self.transfer_task.result()
                job.status = "Done"
                verb = "Downloaded" if job.direction == "Get" else "Uploaded"
                self.log(f"{verb} {job.entry.name} to {job.destination}", details)
                if job.direction == "Get":
                    self.scan_local(self.local_dir)
                elif str(PurePosixPath(job.remote).parent) == self.remote_directory:
                    self.refresh_needed = True
            except (OSError, ValueError, RuntimeError) as error:
                job.status = "Cancelled" if self.cancel.is_set() else "Failed"
                summary = str(error).splitlines()[0] if str(error) else "Unknown error"
                self.log(f"{job.status} {job.direction} {job.entry.name}: {summary}", str(error))
            self.transfer_task = self.active_transfer = None

        if not start_next:
            return
        if self.refresh_needed and not self.browse_task:
            self.refresh_needed = False
            self.list_remote()
        if self.transfer_task or not self.queue_running:
            return
        job = self.next_job()
        if job is None:
            return
        job.status = "Receiving" if job.direction == "Get" else "Sending"
        self.cancel.clear()
        self.active_transfer = job
        self.log(f"{job.direction} {job.entry.name} → {job.destination}")
        if job.direction == "Get":
            self.transfer_task = self.worker.submit(
                download_file, self.client, job, self.managed, self.host, self.port, self.cancel)
        else:
            self.transfer_task = self.worker.submit(
                self.managed.upload, job.local, PurePosixPath(job.remote),
                job.entry.size, self.local_server, self.cancel)

    def next_job(self):
        """The queued job with the highest priority; the earliest queued among equals."""
        waiting = [(job.priority, -index, job) for index, job in enumerate(self.queue)
                   if job.status == "Queued"]
        return max(waiting, key=lambda item: item[:2])[2] if waiting else None

    def set_priority(self, jobs, priority):
        """Set the priority of queued jobs; ones already started or finished are left alone."""
        changed = [job for job in jobs if job.status == "Queued" and job.priority != priority]
        for job in changed:
            job.priority = priority
        if changed:
            names = changed[0].entry.name if len(changed) == 1 else f"{len(changed)} files"
            self.log(f"Priority of {names} set to {PRIORITIES[priority]}")

    def set_queue_running(self, running):
        if running == self.queue_running:
            return
        self.queue_running = running
        if running:
            self.log("Transfer queue started")
        elif self.transfer_task:
            self.log("Transfer queue stopped; the current transfer will finish")
        else:
            self.log("Transfer queue stopped")

    def enqueue(self, from_remote, entry):
        if entry is None or entry.directory:
            self.log("Select a file to transfer")
            return
        if from_remote:
            if not self.direct and (not self.managed or self.starting):
                self.log("Connect over SSH before queuing a download")
                return
            basename = entry.name.rsplit("/", 1)[-1]
            if basename in ("", ".", ".."):
                self.log("The remote file has no usable local filename")
                return
            local = self.local_dir / basename
            if os.path.lexists(local):
                self.log(f"Destination already exists: {local}")
                return
            remote = (str(PurePosixPath(self.remote_directory) / entry.name)
                      if self.managed else entry.name)
            direction = "Get"
        else:
            if not self.managed or self.starting:
                self.log("Connect over SSH before queuing an upload")
                return
            try:
                local = (self.local_dir / entry.name).resolve(strict=True)
            except (OSError, RuntimeError) as error:
                self.log(f"Could not resolve local file: {error}")
                return
            remote = str(PurePosixPath(self.remote_directory) / entry.name)
            direction = "Put"
        if self.managed:
            try:
                transfer_name(entry.name)
            except ValueError as error:
                self.log(str(error))
                return
        job = Transfer(direction, entry, local, remote)
        active = ("Queued", "Receiving", "Sending")
        if any(item.direction == direction and item.destination == job.destination and
               item.status in active for item in self.queue):
            self.log(f"Destination already queued: {job.destination}")
            return
        self.queue.append(job)
        self.log(f"Queued {direction} {entry.name}")

def handle_termination(signum, frame):
    raise KeyboardInterrupt


def launch_options(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--client", help="path to the built tsunami client")
    parser.add_argument("--server-binary", type=Path, help="local Linux tsunamid binary to upload")
    parser.add_argument("--remote-client-binary", type=Path, help="local Linux tsunami receiver to upload")
    parser.add_argument("--direct", action="store_true",
                        help="connect directly to an already-running Tsunami server")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    adjacent = root / "client" / "tsunami"
    local_server = root / "server" / "tsunamid"
    server_binary = (args.server_binary or local_server).resolve()
    client = args.client or (str(adjacent) if adjacent.is_file() else shutil.which("tsunami"))
    if not client or not os.access(client, os.X_OK):
        parser.error("Build the Tsunami client first or supply its path with --client")
    client_binary = (args.remote_client_binary or Path(client)).resolve()
    config_dir = Path.home() / ".config" / "tsunami-ng"
    try:
        config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    return parser, (str(Path(client).resolve()), config_dir, local_server,
                    server_binary, client_binary, args.direct)
