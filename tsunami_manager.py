"""Shared browsing, connections, and transfers for the Tsunami file managers."""
import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
from threading import Event
import time

from dataclasses import replace
from tsunami_profiles import Connection, ServerProfiles, parse_port
from tsunami_sftp import Tree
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


GUI_THEMES = ("system", "light", "dark")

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
    label: str = ""     # path shown for files queued as part of a folder, e.g. photos/2024/a.jpg
    done: int = 0       # bytes transferred so far, as the Tsunami receiver reports
    started: float = 0.0
    average: object = None  # bytes per second over the whole transfer, once it is done
    samples: deque = field(default_factory=lambda: deque(maxlen=64), repr=False)

    RATE_WINDOW = 5.0   # seconds of samples the rate is averaged over

    @property
    def name(self):
        return self.label or self.entry.name

    def begin(self):
        self.done, self.started = 0, time.monotonic()
        self.samples.clear()
        self.samples.append((self.started, 0))

    def record(self, done, _total=None):
        """Called from the transfer thread with the receiver's progress."""
        now = time.monotonic()
        self.done = min(done, self.entry.size)
        self.samples.append((now, self.done))
        while len(self.samples) > 2 and now - self.samples[0][0] > self.RATE_WINDOW:
            self.samples.popleft()

    @property
    def rate(self):
        """Bytes per second over the last few seconds, or None before there is enough to tell."""
        if len(self.samples) < 2:
            return None
        (first_time, first_done), (last_time, last_done) = self.samples[0], self.samples[-1]
        return (last_done - first_done) / (last_time - first_time) if last_time > first_time else None

    @property
    def eta(self):
        rate = self.rate
        return (self.entry.size - self.done) / rate if rate else None

    @property
    def percent(self):
        return 100.0 * self.done / self.entry.size if self.entry.size else 100.0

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


@dataclass
class Expansion:
    """A folder being walked so its files can be queued one by one."""
    task: object
    direction: str
    name: str
    local: Path
    remote: PurePosixPath


def walk_local(root, cancel):
    """Return a Tree of everything under a local directory. Symbolic links are skipped."""
    tree = Tree()

    def visit(directory, relative):
        if cancel.is_set():
            raise RuntimeError("Cancelled")
        holds = False
        with os.scandir(directory) as contents:
            items = sorted(contents, key=lambda item: item.name)
        for item in items:
            child = f"{relative}/{item.name}" if relative else item.name
            try:
                if item.is_dir(follow_symlinks=False):
                    if not visit(item.path, child):
                        tree.empty_folders.append(child)
                    holds = True
                elif item.is_file(follow_symlinks=False):
                    tree.files.append((child, item.stat(follow_symlinks=False).st_size))
                    holds = True
                else:
                    tree.skipped.append(child)
            except PermissionError:
                tree.skipped.append(child)
        return holds

    if not visit(root, ""):
        tree.empty_folders.append("")
    return tree


def duration(seconds):
    """A short duration like 42s, 3:07 or 1:02:09."""
    seconds = max(0, int(round(seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}"
    return f"{minutes}:{seconds:02}" if minutes else f"{seconds}s"


def transfer_rate(bytes_per_second):
    return f"{file_size(bytes_per_second)}/s" if bytes_per_second is not None else ""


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


def download_file(client, job, session, host, port, cancel, progress=None):
    def probe(address, tcp_port, secret):
        # The probe makes several round trips through SSH forwarding, so allow for slow links.
        # Cancel still stops it at once.
        run_client([client, "--probe", address, str(tcp_port)], cancel,
                   timeout=10, env=client_environment(secret))

    if os.path.lexists(job.local):
        raise FileExistsError(f"Destination already exists: {job.local}")
    # Files queued as part of a folder go into subfolders that may not exist yet.
    job.local.parent.mkdir(parents=True, exist_ok=True)
    sender = (session.sender(PurePosixPath(job.remote), cancel, probe) if session
              else nullcontext((host, port, job.remote, "")))
    with tempfile.TemporaryDirectory(prefix=".tsunami-ng-", dir=job.local.parent) as staging:
        with sender as (address, tcp_port, request, secret):
            env = {**(client_environment(secret) or os.environ), "TSUNAMI_NG_PROGRESS": "1"}
            if session:
                # The remote server runs with --punch; the client must punch to match.
                env["TSUNAMI_NG_PUNCH_HOST"] = session.host
            try:
                output, diagnostics = run_client(
                    [client, "--download-file", address, str(tcp_port), request, "download"],
                    cancel, cwd=staging, env=env, progress=progress,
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
        self.current_site = None    # name of the saved site in use, if any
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
        self.expansions = []
        self.expand_cancel = Event()
        self.queue_running = True
        self.host = ""
        self.username = ""
        self.ssh_port = None
        self.port = 46224
        self.local_dir = Path.cwd()
        self.show_hidden = False
        self.show_folders = True
        self.remote_status = "Disconnected"
        self.theme = "classic"          # terminal palette, used by the terminal file manager
        self.gui_theme = "system"       # light or dark, used by the desktop file manager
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
            gui_theme = config.get("appearance", "gui_theme", fallback="system").strip().lower()
            if gui_theme in GUI_THEMES:
                self.gui_theme = gui_theme
            else:
                self.log(f"Unknown GUI theme {gui_theme!r}. Following the system.")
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
        config["appearance"] = {"theme": self.theme, "gui_theme": self.gui_theme}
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
        return (self.browse_task is not None or self.transfer_task is not None or bool(self.expansions)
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
        self.expand_cancel.set()
        self.worker.shutdown(wait=True)
        self.browser.shutdown(wait=True)
        for job in self.queue:
            if job.status == "Queued":
                job.status = "Cancelled"
                self.log(f"Cancelled queued file {job.name}")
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

    def find_site(self, connection, preferred=None):
        """The name of a saved site for this server, preferring the one named."""
        try:
            sites = self.profiles.load_tree().sites
        except (OSError, ValueError):
            return None
        matches = [site.name for site in sites if site.connection.same_server(connection)]
        return preferred if preferred in matches else next(iter(matches), None)

    def connect_server(self, connection, site=None):
        if self.busy:
            self.log("Wait for transfers and browsing to finish before changing the connection")
            return False
        self.current_site = None if self.direct else self.find_site(connection, site)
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
        return True

    def open_bookmark(self, site, bookmark):
        """Open a bookmark's directories, connecting to its site first if needed."""
        connected = (self.managed is not None and not self.starting and self.current_site == site.name
                     and site.connection.same_server(Connection(self.host, self.username, self.ssh_port,
                                                                self.port)))
        if bookmark.remote_directory:
            if connected:
                if self.browse_task:
                    self.log("Wait for the remote listing to finish")
                    return False
                self.list_remote(bookmark.remote_directory)
            elif not self.connect_server(replace(site.connection, remote_directory=bookmark.remote_directory),
                                         site.name):
                return False
        elif not connected and not self.connect_server(site.connection, site.name):
            return False
        if bookmark.local_directory:
            try:
                self.scan_local(Path(bookmark.local_directory).expanduser().resolve())
            except (OSError, RuntimeError) as error:
                self.log(f"Could not open {bookmark.local_directory}: {error}")
        self.log(f"Opened bookmark {bookmark.name} on {site.name}")
        return True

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

    def set_gui_theme(self, theme):
        if theme in GUI_THEMES and theme != self.gui_theme:
            self.gui_theme = theme
            self.config_dirty = True

    def toggle_hidden(self):
        self.show_hidden = not self.show_hidden
        self.config_dirty = True
        self.scan_local(self.local_dir)
        if self.managed and not self.starting:
            self.show_remote_entries()

    def cancel_operation(self, stop_queue=False):
        """Cancel what is running. With stop_queue, also stop the queue so the next file waits;
        only for front ends that can start the queue again."""
        if self.transfer_task:
            self.cancel.set()
            if stop_queue and self.queue_running:
                self.queue_running = False
                self.log(f"Cancelling {self.active_transfer.name}; the queue is stopped. "
                         "Start the queue to continue, or retry the file from its menu.")
        elif self.expansions:
            self.expand_cancel.set()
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

    def shows_new_remote_entry(self, path):
        """Whether an upload to path adds something to the remote listing on screen."""
        try:
            parts = PurePosixPath(path).relative_to(self.remote_directory).parts
        except ValueError:
            return False
        return len(parts) == 1 or parts[0] not in {entry.name for entry in self.remote_entries}

    def poll_tasks(self, start_next=True):
        self.finish_browse()
        self.finish_expansions()
        if self.transfer_task and self.transfer_task.done():
            job = self.active_transfer
            try:
                details = self.transfer_task.result()
                job.status = "Done"
                if job.entry.directory:
                    self.log(f"Created folder {job.destination}")
                else:
                    verb = "Downloaded" if job.direction == "Get" else "Uploaded"
                    job.record(job.entry.size)
                    elapsed = time.monotonic() - job.started
                    job.average = job.entry.size / elapsed if elapsed > 0 else None
                    speed = f", {transfer_rate(job.average)} average" if job.average else ""
                    self.log(f"{verb} {job.name} to {job.destination} "
                             f"({file_size(job.entry.size)} in {duration(elapsed)}{speed})", details)
                if job.direction == "Get":
                    self.scan_local(self.local_dir)
                elif self.shows_new_remote_entry(job.remote):
                    self.refresh_needed = True
            except (OSError, ValueError, RuntimeError) as error:
                job.status = "Cancelled" if self.cancel.is_set() else "Failed"
                summary = str(error).splitlines()[0] if str(error) else "Unknown error"
                self.log(f"{job.status} {job.direction} {job.name}: {summary}", str(error))
            self.transfer_task = self.active_transfer = None

        if not start_next:
            return
        if self.refresh_needed and not self.browse_task:
            self.refresh_needed = False
            self.list_remote()
        if self.transfer_task or not self.queue_running:
            return
        job = self.next_job()
        while job is not None and job.entry.directory and job.direction == "Get":
            # Creating a local folder is instant, so do it here and move on.
            try:
                job.local.mkdir(parents=True, exist_ok=True)
                job.status = "Done"
                self.log(f"Created folder {job.local}")
            except OSError as error:
                job.status = "Failed"
                self.log(f"Could not create folder {job.local}: {error.strerror or error}")
            self.scan_local(self.local_dir)
            job = self.next_job()
        if job is None:
            return
        job.status = "Receiving" if job.direction == "Get" else "Sending"
        self.cancel.clear()
        self.active_transfer = job
        if job.entry.directory:
            self.transfer_task = self.worker.submit(self.managed.make_directories, job.remote, self.cancel)
            return
        self.log(f"{job.direction} {job.name} → {job.destination}")
        job.begin()
        if job.direction == "Get":
            self.transfer_task = self.worker.submit(
                download_file, self.client, job, self.managed, self.host, self.port, self.cancel, job.record)
        else:
            self.transfer_task = self.worker.submit(
                self.managed.upload, job.local, PurePosixPath(job.remote),
                job.entry.size, self.local_server, self.cancel, job.record)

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
            names = changed[0].name if len(changed) == 1 else f"{len(changed)} files"
            self.log(f"Priority of {names} set to {PRIORITIES[priority]}")

    def retry(self, jobs):
        """Queue failed or cancelled jobs again."""
        again = [job for job in jobs if job.status in ("Failed", "Cancelled")]
        for job in again:
            if any(other is not job and other.direction == job.direction and other.destination == job.destination
                   and other.status in ("Queued", "Receiving", "Sending") for other in self.queue):
                continue
            job.status = "Queued"
            job.done = 0
        if again:
            self.log(f"Queued {again[0].name if len(again) == 1 else f'{len(again)} files'} again")

    def remove_jobs(self, jobs):
        """Remove jobs from the queue; a transfer in progress is left alone."""
        removable = {id(job) for job in jobs if job is not self.active_transfer}
        before = len(self.queue)
        self.queue[:] = [job for job in self.queue if id(job) not in removable]
        if before - len(self.queue):
            self.log(f"Removed {before - len(self.queue)} item{'s' * (before - len(self.queue) != 1)} from the queue")

    def clear_finished(self):
        self.remove_jobs([job for job in self.queue if job.status in ("Done", "Failed", "Cancelled")])

    @property
    def queue_state(self):
        """running, stopping (stopped but finishing the current transfer) or stopped."""
        if self.queue_running:
            return "running"
        return "stopping" if self.transfer_task else "stopped"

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
        if entry is None or entry.name == "..":
            self.log("Select a file or folder to transfer")
            return
        if entry.directory:
            self.enqueue_folder(from_remote, entry)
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
        try:
            if self.add_job(Transfer(direction, entry, local, remote)):
                self.log(f"Queued {direction} {entry.name}")
        except ValueError as error:
            self.log(str(error))

    def add_job(self, job):
        """Queue a job; False if its destination is already queued. ValueError if it cannot be sent."""
        if self.managed and not job.entry.directory:
            transfer_name(job.entry.name)
        active = ("Queued", "Receiving", "Sending")
        if any(item.direction == job.direction and item.destination == job.destination and
               item.status in active for item in self.queue):
            if not job.label:
                self.log(f"Destination already queued: {job.destination}")
            return False
        self.queue.append(job)
        return True

    def enqueue_folder(self, from_remote, entry):
        if not self.managed or self.starting:
            self.log("Shared-file servers have no folders to download" if self.direct and from_remote
                     else "Connect over SSH before queuing a folder")
            return
        local = self.local_dir / entry.name
        remote = PurePosixPath(self.remote_directory) / entry.name
        if not self.expansions:
            self.expand_cancel.clear()
        if from_remote:
            task = self.browser.submit(self.managed.walk, str(remote), self.expand_cancel)
        else:
            task = self.browser.submit(walk_local, local, self.expand_cancel)
        self.expansions.append(Expansion(task, "Get" if from_remote else "Put", entry.name, local, remote))
        self.log(f"Listing {remote if from_remote else local} to queue its files")

    def finish_expansions(self):
        for expansion in [item for item in self.expansions if item.task.done()]:
            self.expansions.remove(expansion)
            try:
                tree = expansion.task.result()
            except (OSError, ValueError, RuntimeError) as error:
                self.log(f"Could not list {expansion.name}: {error}")
                continue
            self.queue_tree(expansion, tree)

    def queue_tree(self, expansion, tree):
        """Queue every file in a walked folder, plus jobs that create its empty folders."""
        download = expansion.direction == "Get"
        queued = folders = existing = duplicates = 0
        unsendable = []
        items = [(relative, FileEntry(relative.rsplit("/", 1)[-1], size)) for relative, size in tree.files]
        items += [(relative, FileEntry(relative.rsplit("/", 1)[-1] or expansion.name, 0, True))
                  for relative in tree.empty_folders]
        for relative, entry in items:
            local = expansion.local / relative if relative else expansion.local
            remote = expansion.remote / relative if relative else expansion.remote
            label = f"{expansion.name}/{relative}" if relative else expansion.name
            if download and os.path.lexists(local):
                existing += 1
                continue
            try:
                added = self.add_job(Transfer(expansion.direction, entry, local, str(remote), label=label))
            except ValueError:
                unsendable.append(label)
                continue
            if not added:
                duplicates += 1
            elif entry.directory:
                folders += 1
            else:
                queued += 1
        notes = [f"{folders} empty folder{'s' * (folders != 1)} to create" if folders else "",
                 f"{existing} already in {expansion.local}, skipped" if existing else "",
                 f"{duplicates} already queued" if duplicates else "",
                 f"{len(tree.skipped)} links or special files skipped" if tree.skipped else "",
                 f"{len(unsendable)} with names Tsunami cannot send skipped" if unsendable else ""]
        verb = "download" if download else "upload"
        summary = f"Queued {queued} file{'s' * (queued != 1)} from {expansion.name} to {verb}"
        details = "\n".join([*(f"Skipped link or special file: {path}" for path in tree.skipped),
                              *(f"Skipped (name not supported by Tsunami): {path}" for path in unsendable)])
        self.log(summary + "".join(f"; {note}" for note in notes if note), details)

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
