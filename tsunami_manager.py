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


@dataclass
class Transfer:
    direction: str
    entry: FileEntry
    local: Path
    remote: str
    status: str = "Queued"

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
        run_client([client, "--probe", address, str(tcp_port)], cancel,
                   timeout=1, env=client_environment(secret))

    if os.path.lexists(job.local):
        raise FileExistsError(f"Destination already exists: {job.local}")
    sender = (session.sender(PurePosixPath(job.remote), cancel, probe) if session
              else nullcontext((host, port, job.remote, "")))
    with tempfile.TemporaryDirectory(prefix=".tsunami-ng-", dir=job.local.parent) as staging:
        with sender as (address, tcp_port, request, secret):
            try:
                output, diagnostics = run_client(
                    [client, "--download-file", address, str(tcp_port), request, "download"],
                    cancel, cwd=staging, env=client_environment(secret),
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
        self.transfer_task = None
        self.active_transfer = None
        self.host = ""
        self.username = ""
        self.ssh_port = None
        self.port = 46224
        self.local_dir = Path.cwd()
        self.show_hidden = False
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
        config["panes"] = {"local_directory": str(self.local_dir), "show_hidden": str(self.show_hidden)}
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
        except (OSError, ValueError, RuntimeError) as error:
            target = self.host if self.direct else self.ssh_target
            self.log(f"Could not browse {target}: {error}")
            if self.starting:
                self.stop_remote()
                self.remote_status = f"{target} (connection failed)"
            else:
                self.remote_status = self.remote_caption() + " (listing failed)"
        finally:
            self.browse_task = None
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
        if self.transfer_task:
            return
        for job in self.queue:
            if job.status != "Queued":
                continue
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
            break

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
