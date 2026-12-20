"""Shared browsing, connections, and transfers for the Tsunami file managers."""
import argparse
import hashlib
from collections import deque
import queue as queues
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
import os
from pathlib import Path, PurePosixPath
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from threading import Event
import threading
import time

from dataclasses import replace
import tsunami_debug
from tsunami_compress import (MIN_SIZE, TOOLS, Skipped, choose, compress_local, decompress_local, local_tools,
                              percent)
from tsunami_profiles import Connection, ServerProfiles, parse_port
from tsunami_platform import pread, private_folder, wait_readable
from tsunami_resume import (MIN_RESUME, SAMPLE, ResumeStore, local_samples, partial_name, remote_partial,
                            resume_key, sample_offsets)
from tsunami_sftp import Tree
from tsunami_ssh import Reconnected, RemoteSession, progress_line, run_client, transfer_name
from tsunami_stream import (STREAM_BYTES, STREAM_FILES, STREAM_MAX_SIZE, STREAM_NAME_BYTES, StreamUnavailable,
                            download_stream, name_bytes, run_streams, streamable, upload_stream)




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


@dataclass(frozen=True)
class FileEntry:
    name: str
    size: int
    directory: bool = False
    modified: object = None     # seconds since the epoch, or None where the listing has no time


GUI_THEMES = ("system", "light", "dark")
TERMINAL_THEMES = ("classic", "catppuccin", "gruvbox", "tokyonight", "dracula", "nord", "solarized")
TOOLKITS = ("auto", "gtk", "qt")    # desktop interface; auto picks Qt on KDE Plasma and similar desktops

# Times a transfer is queued again after the SSH connection is lost under it and a new login
# replaces it, before it is given up as failed.
MAX_RECONNECTS = 3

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
    verified: str = ""  # Waiting, Checking, Verified, Mismatch or Not checked, when checks are on
    note: str = ""      # what an active transfer is doing besides sending, such as compressing
    compression: str = ""   # how compression went, for the log
    ended: float = 0.0  # when it finished or failed, as time.time()
    elapsed: object = None  # seconds the transfer took, once it is done
    error: str = ""     # why it failed or was cancelled, in one line
    rush: bool = False  # queued with "now": goes ahead of every other waiting file
    kept: int = 0       # bytes saved in a partial file that a retry carries on from
    resumed: int = 0    # bytes this transfer kept from an earlier attempt
    move: bool = False  # delete the original once the copy is checked (SHA-256) and matches
    move_root: str = "" # for a file moved with its folder: that folder, emptied folders go up to it
    reconnects: int = 0 # times it was queued again after the SSH connection was lost under it
    samples: deque = field(default_factory=lambda: deque(maxlen=64), repr=False)

    RATE_WINDOW = 5.0   # seconds of samples the rate is averaged over

    @property
    def name(self):
        return self.label or self.entry.name

    def begin(self, done=0):
        self.done, self.started = done, time.monotonic()
        self.samples.clear()
        self.samples.append((self.started, done))

    def resume_from(self, done):
        """Count the kept part as done, without it showing in the rate or the time taken."""
        self.resumed = done
        self.begin(done)

    def record(self, done, total=None):
        """Called from the transfer thread with the receiver's progress. A compressed copy has
        its own total, so its progress is scaled to the original file."""
        if total and total != self.entry.size:
            done = done * self.entry.size // total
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

    def end(self, status, error=""):
        """Mark a job finished: Done, Failed or Cancelled."""
        self.status, self.ended = status, time.time()
        self.error = (str(error).splitlines() or [""])[0] if error else ""

    def compressing(self, read):
        self.note = f"compressing {100 * read // self.entry.size if self.entry.size else 0}%"

    @property
    def eta(self):
        rate = self.rate
        return (self.entry.size - self.done) / rate if rate else None

    @property
    def percent(self):
        return 100.0 * self.done / self.entry.size if self.entry.size else 100.0

    @property
    def priority_name(self):
        return "Now" if self.rush and self.status == "Queued" else PRIORITIES[self.priority]

    @property
    def destination(self):
        return str(self.local) if self.direction == "Get" else self.remote


@dataclass
class Pane:
    entries: list           # what the pane shows: every entry, or those matching the filter
    selected: int = 0
    offset: int = 0
    filter: str = ""        # show only names containing this, ignoring case
    every: list = None      # all entries while a filter narrows them

    def replace(self, entries):
        previous = self.current
        self.every = entries if self.filter else None
        self.entries = self.matching(entries)
        self.select(previous)
        self.offset = 0

    @property
    def all_entries(self):
        return self.entries if self.every is None else self.every

    def matching(self, entries):
        needle = self.filter.casefold()
        return [entry for entry in entries if needle in entry.name.casefold() and entry.name != ".."] \
            if needle else entries

    def set_filter(self, text):
        """Narrow the entries to names containing text; empty text shows them all again."""
        previous, everything = self.current, self.all_entries
        self.filter = text
        self.every = everything if text else None
        self.entries = self.matching(everything)
        self.select(previous)
        self.offset = 0

    def select(self, previous):
        self.selected = next(
            (i for i, entry in enumerate(self.entries) if previous and entry.name == previous.name),
            0,
        )

    @property
    def current(self):
        return self.entries[self.selected] if self.entries else None

    def move(self, amount):
        self.selected = min(max(0, self.selected + amount), max(0, len(self.entries) - 1))


# Transfer rate limits, in KB/s (1000 bytes a second). Tsunami never sends slower than
# 1 Mbit/s (125 KB/s), nor faster than 40 Gbit/s.
MIN_RATE_LIMIT = 125
MAX_RATE_LIMIT = 5_000_000
DEFAULT_RATE_LIMIT = 10_000


def clamp_rate_limit(kilobytes):
    return max(MIN_RATE_LIMIT, min(MAX_RATE_LIMIT, int(kilobytes)))


def megabits(kilobytes):
    """KB/s as the megabits per second the Tsunami programs take."""
    return kilobytes * 8 / 1000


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
    rush: bool = False      # queue its files to go next
    move: bool = False      # move rather than copy: originals go once their copies check out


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
    return f"{file_size(round(bytes_per_second))}/s" if bytes_per_second is not None else ""


def file_size(size):
    unit = "B"
    value = size
    for next_unit in ("KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        if value < 1024:
            break
        value /= 1024
        unit = next_unit
    return f"{value} {unit}" if unit == "B" else f"{value:.1f} {unit}"


def modified_time(timestamp):
    """A file's last-modified time as shown in the file lists, or "" when it is not known."""
    if timestamp is None:
        return ""
    try:
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return ""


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


def download_file(client, job, host, port, cancel, progress=None, max_rate=None):
    """Download one file from a shared-file server reached directly (no SSH)."""
    if os.path.lexists(job.local):
        raise FileExistsError(f"Destination already exists: {job.local}")
    job.local.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".tsunami-ng-", dir=job.local.parent) as staging:
        output, diagnostics = run_client(
            [client, "--download-file", host, str(port), job.remote, "download"],
            cancel, cwd=staging, progress=progress,
            env={**{key: value for key, value in os.environ.items() if key != "TSUNAMI_NG_MAX_RATE"},
                 "TSUNAMI_NG_PROGRESS": "1", **({"TSUNAMI_NG_MAX_RATE": f"{max_rate:g}"} if max_rate else {})})
        if cancel.is_set():
            raise RuntimeError("Cancelled")
        received = Path(staging) / "download"
        if received.stat().st_size != job.entry.size:
            raise OSError("Downloaded size differs from the queued size. Refresh and try again.")
        os.link(received, job.local)
    return "\n".join(filter(None, (os.fsdecode(output).strip(), diagnostics)))


BATCH_MARKER = b"TSUNAMI-NG-BATCH "
BATCH_FILES = 500           # most files one remote server is started for
BATCH_NAME_BYTES = 64000    # and the most bytes of their names, which go on its command line


def batch_key(job):
    """The name a batch's sender serves a job's file by."""
    return job.remote if job.direction == "Get" else str(job.local)


def batchable(job):
    """Whether a file can go in a batch; uploads with line breaks in a path go one at a time."""
    if job.entry.directory:
        return False
    return job.direction == "Get" or not any(mark in path for path in (str(job.local), job.remote)
                                              for mark in "\r\n")


class TransferBatch:
    """Transfers in one direction over one SSH session and one Tsunami connection, a file at a time.

    The transfer thread asks for each next file through events, and the main thread
    answers through requests with a queued job or None to end the batch. Choosing at
    that moment keeps priorities, Stop queue and Cancel working as for single files.
    """

    def __init__(self, first, allowed, wake, compress=False, stream=False):
        # A stream batch's first is a list of jobs, and each answer to "need" is a list too.
        self.first, self.allowed, self.stream = first, allowed, stream
        self.direction = (first[0] if stream else first).direction
        self.compress = compress
        self.events, self.requests = queues.Queue(), queues.Queue()
        self.wake = wake
        self.resumes = None     # the ResumeStore, for batches that can keep partial files
        self.max_rate = None    # Mbit/s the sender may not exceed, when rates are limited

    def report(self, *event):
        self.events.put(event)
        self.wake()

    def next_job(self, cancel):
        self.report("need")
        while True:
            if cancel.is_set():
                raise RuntimeError("Cancelled")
            try:
                return self.requests.get(timeout=0.1)
            except queues.Empty:
                pass


class LineReader:
    """Lines from a pipe, waiting at most a moment at a time so Cancel is noticed."""

    def __init__(self, stream):
        self.stream, self.buffer = stream, b""

    def readline(self, cancel):
        while b"\n" not in self.buffer:
            if cancel.is_set():
                raise RuntimeError("Cancelled")
            if wait_readable([self.stream], 0.2):
                chunk = os.read(self.stream.fileno(), 65536)
                if not chunk:
                    line, self.buffer = self.buffer, b""
                    return line or None
                self.buffer += chunk
        line, self.buffer = self.buffer.split(b"\n", 1)
        return line


class OutputReader:
    """Lines a running process appends to a file, waiting a moment at a time so Cancel is noticed."""

    def __init__(self, stream, process):
        self.stream, self.process = stream, process
        self.offset, self.buffer = 0, b""

    def readline(self, cancel):
        while b"\n" not in self.buffer:
            if cancel.is_set():
                raise RuntimeError("Cancelled")
            finished = self.process.poll() is not None
            data = pread(self.stream, 65536, self.offset)
            if data:
                self.offset += len(data)
                self.buffer += data
            elif finished:
                line, self.buffer = self.buffer, b""
                return line or None
            else:
                cancel.wait(0.05)
        line, self.buffer = self.buffer.split(b"\n", 1)
        return line


class Refused(Exception):
    """The receiver turned down one file but can take the next."""


def run_jobs(batch, cancel, transfer):
    """Transfer batch.first, then each file the main thread hands over, until it hands over None."""
    job = batch.first
    while job is not None:
        try:
            details = transfer(job)
        except (OSError, Refused) as error:
            batch.report("failed", job, error)   # this file only; the session is fine
        else:
            batch.report("done", job, details)
        job = batch.next_job(cancel)


SAVED_MARKER = b"TSUNAMI-NG-SAVED "
RESUMED_MARKER = b"TSUNAMI-NG-RESUMED "


def exchange(process, lines, job, request, destination, cancel, resume="", saved=None):
    """Ask the batch client for one file and follow its progress until it is done.
    Raises Refused when only this file failed, RuntimeError when the session is over.
    resume is "BYTES:SIZE" to keep that much of the partial file; saved is called with
    the bytes, from the start, that the receiver has safely written so far."""
    preamble, details = [], []   # lines before this file's START, then its own
    try:
        process.stdin.write(os.fsencode(request) + b"\0" + os.fsencode(destination) + b"\0"
                            + resume.encode("ascii") + b"\0")
        process.stdin.flush()
    except OSError as error:
        raise RuntimeError(f"The Tsunami client stopped unexpectedly: {error}") from error
    while True:
        line = lines.readline(cancel)
        if line is None:
            raise RuntimeError("\n".join(preamble + details) or "The Tsunami client stopped unexpectedly")
        update = progress_line(line)
        if update is not None:
            job.record(*update)
        elif line.startswith(SAVED_MARKER) and line[len(SAVED_MARKER):].strip().isdigit():
            if saved is not None:
                saved(int(line[len(SAVED_MARKER):]))
        elif line.startswith(RESUMED_MARKER) and line[len(RESUMED_MARKER):].strip().isdigit():
            job.resume_from(int(line[len(RESUMED_MARKER):]))
        elif line.startswith(BATCH_MARKER) and line[len(BATCH_MARKER):].split():
            outcome = line[len(BATCH_MARKER):].split()[0]
            if outcome == b"START":
                preamble, details = preamble + details, []
            elif outcome == b"DONE":
                return "\n".join(details).strip()
            if outcome == b"REFUSED":
                raise Refused("\n".join(details) or "The receiver refused the file")
            if outcome == b"FAILED":
                text = "\n".join(details or preamble)
                if "No Tsunami UDP packets received" in text:
                    text = (f"Tsunami connected through SSH, but no UDP data reached this client.\n{text}"
                            if job.direction == "Get" else
                            f"Tsunami connected through SSH, but no UDP data reached the server. "
                            f"Check that its firewall accepts UDP from this machine.\n{text}")
                raise RuntimeError(text or "Tsunami transfer failed")
        else:
            details.append(os.fsdecode(line))


class Compression:
    """Whether a batch's large files can be compressed, and with which tool; decided at the
    first large file, so small batches never ask the server."""

    UNSET = object()

    def __init__(self, session, batch, cancel):
        self.session, self.batch, self.cancel = session, batch, cancel
        self.chosen = self.UNSET

    def tool(self, job):
        if not self.batch.compress or job.entry.size < MIN_SIZE:
            return None
        if self.chosen is self.UNSET:
            local = local_tools()
            try:
                remote = self.session.compression_tools(self.cancel)
            except (OSError, RuntimeError):
                if self.cancel.is_set():
                    raise
                remote = frozenset()
            self.chosen = choose(local, remote)
            if not getattr(self.session, "compression_noted", False):
                self.session.compression_noted = True
                if self.chosen:
                    self.batch.report("log", f"Compressing files of {file_size(MIN_SIZE)} or more with "
                                             f"{self.chosen} when it makes them smaller")
                else:
                    missing = [side for side, tools in (("this computer", local), ("the server", remote))
                               if not tools]
                    self.batch.report("log", "Sending files uncompressed: "
                                      + (f"{' and '.join(missing)} {'have' if len(missing) > 1 else 'has'} "
                                         "neither zstd nor lz4" if missing else "no compression tool on both sides"))
        return self.chosen


def download_batch(client, session, batch, cancel):
    """Run a download TransferBatch: one remote server for every allowed path, one client for them all."""
    def probe(address, tcp_port, secret):
        # The probe makes several round trips through SSH forwarding, so allow for slow links.
        run_client([client, "--probe", address, str(tcp_port)], cancel,
                   timeout=10, env=client_environment(secret))

    compression = Compression(session, batch, cancel)

    def fetch(job):
        if os.path.lexists(job.local):
            raise FileExistsError(f"Destination already exists: {job.local}")
        # Files queued as part of a folder go into subfolders that may not exist yet.
        job.local.parent.mkdir(parents=True, exist_ok=True)
        resume = Resume(session, batch, job, cancel)
        # A kept part is of the original file, so a resumed transfer is never compressed.
        tool = None if resume.request or not work else compression.tool(job)
        packed = None
        if tool:
            job.note = "compressing on the server"
            try:
                packed, size = session.compress_remote(tool, job.remote, work, cancel, job.compressing)
            except Skipped as reason:
                job.compression = f"sent uncompressed: {reason}"
            finally:
                job.note = ""
        if packed is None:
            return resume.run(lambda request, saved: receive(process, lines, job, resume.partial, cancel,
                                                            request, saved))
        staging = Path(tempfile.mkdtemp(prefix=".tsunami-ng-", dir=job.local.parent))
        try:
            received = staging / ("download" + TOOLS[tool]["suffix"])
            details = exchange(process, lines, job, packed, received, cancel)
            job.note = "decompressing"
            decompress_local(tool, received, staging / "download", cancel)
            received.unlink()
            job.compression = f"{tool} to {percent(size, job.entry.size)}"
            return receive(None, None, job, staging / "download", cancel, details=details)
        finally:
            job.note = ""
            shutil.rmtree(staging, ignore_errors=True)

    sources = [PurePosixPath(path) for path in batch.allowed]
    with session.sender(sources, cancel, probe) as (address, tcp_port, secret, work):
        # The remote server runs with --punch, so the client punches to match.
        env = {**os.environ, "TSUNAMI_NG_PASSPHRASE": secret, "TSUNAMI_NG_PROGRESS": "1",
               "TSUNAMI_NG_PUNCH_HOST": session.host}
        env.pop("TSUNAMI_NG_MAX_RATE", None)
        if batch.max_rate:
            env["TSUNAMI_NG_MAX_RATE"] = f"{batch.max_rate:g}"     # the server sends no faster
        with subprocess.Popen([client, "--download-batch", address, str(tcp_port)], env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE) as process:
            lines = LineReader(process.stderr)
            try:
                run_jobs(batch, cancel, fetch)
            finally:
                if process.poll() is None and cancel.is_set():
                    process.kill()
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def receive(process, lines, job, received, cancel, resume="", saved=None, details=None):
    """Have the batch client fetch one file into received, then link it into place.
    With details, the file is already there, decompressed."""
    if details is None:
        details = exchange(process, lines, job, job.remote, received, cancel, resume, saved)
    if received.stat().st_size != job.entry.size:
        raise OSError("Downloaded size differs from the queued size. Refresh and try again.")
    os.link(received, job.local)
    received.unlink()
    return details


class Resume:
    """Keeping and carrying on from the part of a file a stopped Tsunami transfer saved."""

    def __init__(self, session, batch, job, cancel):
        self.store, self.job, self.session, self.batch = batch.resumes, job, session, batch
        self.key = resume_key(session, job)
        download = job.direction == "Get"
        self.partial = partial_name(job.local) if download else remote_partial(job)
        self.source = None if download else os.stat(job.local)
        self.request = ""
        record = self.store.get(self.key) if self.store is not None else None
        job.kept = job.resumed = 0
        if record and record.get("saved", 0) >= MIN_RESUME and record.get("size") == job.entry.size:
            problem = self.check(record, cancel)
            if problem:
                batch.report("log", f"Starting {job.name} over: {problem}")
                self.discard()
            else:
                self.request = f"{record['saved']}:{job.entry.size}"
                job.kept = record["saved"]
                batch.report("log", f"Resuming {job.name} after the {file_size(job.kept)} kept earlier "
                                    f"({100 * job.kept // job.entry.size}%)")
        elif record:
            self.discard()

    def check(self, record, cancel):
        """Why a kept part no longer fits its file, or None if it does."""
        if self.job.direction == "Put":
            if (self.source.st_size, self.source.st_mtime_ns) != (record.get("size"), record.get("mtime_ns")):
                return "the local file changed since it was stopped"
            return None     # the receiver checks that its partial file is still there
        try:
            info = os.lstat(self.partial)
        except OSError:
            return "the kept part is gone"
        if not stat.S_ISREG(info.st_mode) or info.st_size < record["saved"]:
            return "the kept part is incomplete"
        offsets = sample_offsets(record["saved"])
        theirs = self.session.samples(self.job.remote, offsets, SAMPLE, cancel)
        try:
            ours = local_samples(self.partial, offsets)
        except OSError:
            return "the kept part cannot be read"
        if theirs != ours:
            return "the file on the server changed since it was stopped"
        return None

    def saved(self, done):
        if self.store is None or done < MIN_RESUME:
            return
        self.job.kept = done
        extra = {"mtime_ns": self.source.st_mtime_ns} if self.source else {}
        self.store.save(self.key, saved=done, size=self.job.entry.size, partial=str(self.partial), **extra)

    def discard(self):
        """Forget the kept part and remove its file."""
        self.job.kept = 0
        if self.store is not None:
            self.store.drop(self.key)
        if self.job.direction == "Get":
            try:
                os.unlink(self.partial)
            except OSError:
                pass
        else:
            self.session.remove_quietly(self.partial)

    def run(self, transfer):
        """Transfer with resuming; a failure keeps the saved part when it is worth keeping."""
        try:
            details = transfer(self.request, self.saved)
        except BaseException:
            if self.job.kept < MIN_RESUME:
                self.discard()
            raise
        if self.request and not self.job.resumed:
            self.batch.report("log", f"Sent {self.job.name} in full: the kept part was no longer on the server")
        self.job.kept = 0
        if self.store is not None:
            self.store.drop(self.key)
        return details


def upload_batch(session, batch, local_server, cancel):
    """Run an upload TransferBatch: one local server for every allowed file, one receiver on the
    server for them all, which creates missing folders and refuses existing destinations."""
    compression = Compression(session, batch, cancel)

    def send(job):
        if job.local.stat().st_size != job.entry.size:
            raise OSError("Local file size changed after it was queued")
        resume = Resume(session, batch, job, cancel)
        # A kept part is of the original file, so a resumed transfer is never compressed.
        tool = None if resume.request else compression.tool(job)
        packed = None
        if tool:
            suffix = TOOLS[tool]["suffix"]
            target = work / f"c{suffix}"
            job.note = "compressing"
            try:
                packed = compress_local(tool, job.local, target, job.entry.size, cancel, job.compressing)
            except Skipped as reason:
                job.compression = f"sent uncompressed: {reason}"
            finally:
                job.note = ""
        if packed is None:
            return resume.run(lambda request, saved: exchange(process, lines, job, job.local, job.remote, cancel,
                                                             request, saved))
        # The copy lands beside its destination, then the server decompresses it into place.
        remote = str(PurePosixPath(job.remote).parent / f".tsunami-ng-z.{secrets.token_hex(6)}{suffix}")
        installed = False
        try:
            try:
                details = exchange(process, lines, job, target, remote, cancel)
            finally:
                target.unlink(missing_ok=True)
            job.note = "decompressing on the server"
            try:
                session.install_compressed(tool, remote, job.remote, job.entry.size, cancel)
            except RuntimeError as error:
                if cancel.is_set():
                    raise
                raise Refused(str(error)) from error
            installed = True
        finally:
            job.note = ""
            if not installed:
                session.remove_quietly(remote)
        job.compression = f"{tool} to {percent(packed, job.entry.size)}"
        return details

    sources = [Path(path) for path in batch.allowed]
    with session.receiver_batch(sources, local_server, cancel, batch.max_rate) as (process, output, work):
        lines = OutputReader(output, process)
        run_jobs(batch, cancel, send)


VERIFY_FILES = 200           # most files checked with one remote command
VERIFY_NAME_BYTES = 64000    # and the most bytes of their names, which go on its command line


def local_checksum(path, cancel):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(1 << 20):
            if cancel.is_set():
                raise RuntimeError("Cancelled")
            digest.update(chunk)
    return digest.hexdigest()


def verify_files(session, jobs, cancel):
    """SHA-256 both copies of each finished transfer; returns (job, local, remote, problem) tuples.
    The server hashes its copies while this thread hashes the local ones."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        theirs = pool.submit(session.checksums, [job.remote for job in jobs], cancel)
        ours = []
        try:
            for job in jobs:
                try:
                    ours.append((local_checksum(job.local, cancel), ""))
                except OSError as error:
                    ours.append((None, f"Could not read {job.local}: {error.strerror or error}"))
        except RuntimeError:
            cancel.set()    # stop the remote command too, so leaving the pool does not wait for it
            raise
        remote = theirs.result()
    return [(job, mine, other, problem) for job, (mine, problem), other in zip(jobs, ours, remote)]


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
        # This session's activity; the log file keeps every session's.
        self.messages = deque(maxlen=5000)
        self.message_count = 0          # lines logged so far, so windows can add just the new ones
        if tsunami_debug.path():
            self.log(f"Writing a debug log to {tsunami_debug.path()}")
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
        self.batch = None
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "tsunami-ng"
        self.resumes = ResumeStore(cache / "resume.json")
        self.streaming = True           # small files go many to a tar stream over SSH, unless the server can't
        self.local_changed = False      # downloads landed in the local folder since it was last read
        self.local_scanned = 0.0
        self.remote_refreshed = 0.0
        self.queue_running = True
        self.verify = False             # check each transfer's SHA-256 against the other side
        self.compress = True            # compress large files with zstd or lz4 when both sides have it
        self.verify_task = None
        self.verify_jobs = []
        self.verify_cancel = Event()
        self.move_tasks = []            # (future, jobs) deleting the originals of moved files
        self.host = ""
        self.username = ""
        self.ssh_port = None
        self.port = 46224
        self.local_dir = Path.cwd()
        self.show_hidden = False
        self.show_folders = True
        self.folders_first = True       # desktop file lists keep folders above files, however sorted
        self.log_beside_queue = False   # desktop: the activity log beside the transfer lists, not a tab
        self.rate_limited = False       # cap Tsunami transfers at the limits below
        self.download_limit = DEFAULT_RATE_LIMIT    # KB/s
        self.upload_limit = DEFAULT_RATE_LIMIT      # KB/s
        self.remote_status = "Disconnected"
        self.theme = "classic"          # terminal palette, used by the terminal file manager
        self.gui_theme = "system"       # light or dark, used by the desktop file manager
        self.toolkit = "auto"           # GTK or Qt for the desktop file manager, from its next start
        self.config_dirty = not self.config_path.exists()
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
            self.folders_first = config.getboolean("panes", "folders_first", fallback=True)
            self.log_beside_queue = config.getboolean("panes", "log_beside_queue", fallback=False)
            self.verify = config.getboolean("transfers", "verify", fallback=False)
            self.compress = config.getboolean("transfers", "compress", fallback=True)
            self.rate_limited = config.getboolean("transfers", "rate_limited", fallback=False)
            for name in ("download_limit", "upload_limit"):
                try:
                    setattr(self, name, clamp_rate_limit(config.getint("transfers", name,
                                                                       fallback=DEFAULT_RATE_LIMIT)))
                except ValueError:
                    self.log(f"Ignoring {name} in the settings: not a whole number of KB/s")
            theme = config.get("appearance", "theme", fallback="classic").strip().lower()
            if theme in TERMINAL_THEMES:
                self.theme = theme
            else:
                self.log(f"Unknown theme {theme!r}. Using Classic.")
            gui_theme = config.get("appearance", "gui_theme", fallback="system").strip().lower()
            if gui_theme in GUI_THEMES:
                self.gui_theme = gui_theme
            else:
                self.log(f"Unknown GUI theme {gui_theme!r}. Following the system.")
            toolkit = config.get("appearance", "toolkit", fallback="auto").strip().lower()
            if toolkit in TOOLKITS:
                self.toolkit = toolkit
            else:
                self.log(f"Unknown interface toolkit {toolkit!r}. Choosing one for the desktop.")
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
                           "show_folders": str(self.show_folders), "folders_first": str(self.folders_first),
                           "log_beside_queue": str(self.log_beside_queue)}
        config["appearance"] = {"theme": self.theme, "gui_theme": self.gui_theme, "toolkit": self.toolkit}
        config["transfers"] = {"verify": str(self.verify), "compress": str(self.compress),
                               "rate_limited": str(self.rate_limited),
                               "download_limit": str(self.download_limit), "upload_limit": str(self.upload_limit)}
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
        self.add_messages(records)
        # Logged from an except block, the debug log gets the traceback of the error too.
        tsunami_debug.log.info("%s", "\n".join([str(message), *details.splitlines()]),
                               exc_info=sys.exc_info()[1] is not None)
        try:
            fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8", errors="backslashreplace") as stream:
                stream.write("".join(record.text + "\n" for record in records))
        except OSError as error:
            self.add_messages([LogLine(local_timestamp(), f"Could not write history: {error}")])

    def add_messages(self, records):
        self.messages.extend(records)
        self.message_count += len(records)

    def new_messages(self, shown):
        """Lines logged since a window had shown shown of them, as many as are still kept."""
        new = self.message_count - shown
        return list(self.messages)[-new:] if new > 0 else []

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
                        entries.append(FileEntry(item.name, info.st_size, stat.S_ISDIR(info.st_mode), info.st_mtime))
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
                or self.verify_task is not None or bool(self.move_tasks)
                or any(job.status == "Queued" or job.verified == "Waiting" for job in self.queue))

    def start(self):
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.browser = ThreadPoolExecutor(max_workers=1)
        self.verifier = ThreadPoolExecutor(max_workers=1)
        self.scan_local(self.local_dir)
        if self.direct:
            self.list_remote()

    def close(self):
        self.cancel.set()
        self.browse_cancel.set()
        self.expand_cancel.set()
        self.verify_cancel.set()
        self.worker.shutdown(wait=True)
        self.browser.shutdown(wait=True)
        self.verifier.shutdown(wait=True)
        for job in self.queue:
            if job.status == "Queued":
                job.end("Cancelled", "The program was closed before it started")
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

    def set_toolkit(self, toolkit):
        if toolkit in TOOLKITS and toolkit != self.toolkit:
            self.toolkit = toolkit
            self.config_dirty = True
            names = {"auto": "the one that suits the desktop", "gtk": "GTK", "qt": "Qt"}
            self.log(f"The desktop interface will use {names[toolkit]} from its next start")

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
                what = self.active_transfer.name if self.active_transfer else "the transfer"
                self.log(f"Cancelling {what}; the queue is stopped. "
                         "Start the queue to continue, or retry the file from its menu.")
        elif self.expansions:
            self.expand_cancel.set()
        elif self.browse_task:
            self.browse_cancel.set()
        elif self.verify_task:
            self.verify_cancel.set()
            self.skip_checks("Checks cancelled")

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

    def jobs_within(self, remote, path, statuses=("Queued", "Receiving", "Sending")):
        """Transfers in the given states that use path or anything inside it."""
        found = []
        for job in self.queue:
            if job.status not in statuses:
                continue
            if remote:
                if PurePosixPath(job.remote).is_relative_to(path):
                    found.append(job)
            elif Path(job.local).is_relative_to(path):
                found.append(job)
        return found

    def queued_within(self, remote, path):
        """Whether a waiting or running transfer uses path or anything inside it."""
        return bool(self.jobs_within(remote, path))

    def waiting_to_delete(self, remote, entries):
        """How many queued transfers deleting entries would take off the queue."""
        base = PurePosixPath(self.remote_directory) if remote else self.local_dir
        return len({id(job) for entry in entries if entry.name != ".."
                    for job in self.jobs_within(remote, base / entry.name, ("Queued",))})

    def delete(self, remote, entries):
        entries = [entry for entry in entries if entry.name != ".."]
        if not entries:
            self.log("Select files or folders to delete")
            return
        if remote and not self.can_change(True):
            self.log("Connect over SSH before changing remote files")
            return
        base = PurePosixPath(self.remote_directory) if remote else self.local_dir
        running = [entry.name for entry in entries
                   if self.jobs_within(remote, base / entry.name, ("Receiving", "Sending"))]
        if running:
            self.log(f"Cannot delete while transferring: {', '.join(running)}. "
                     "Cancel the transfer first, then delete.")
            return
        # Queued transfers of what is deleted could only fail, so they leave the queue with it.
        waiting = [job for entry in entries for job in self.jobs_within(remote, base / entry.name, ("Queued",))]
        if waiting:
            self.remove_jobs(waiting)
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
        if self.verify_task:
            self.verify_cancel.set()
        self.skip_checks("The SSH session closed before")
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

    def wake(self):
        """Called from transfer threads when they need the main loop; front ends may poll sooner."""

    def rate_cap(self, direction):
        """Mbit/s a Tsunami transfer in direction (Get or Put) may use, or None for no limit.
        A batch takes the limit when it starts; small files sent over SSH are not limited."""
        if not self.rate_limited:
            return None
        return megabits(self.download_limit if direction == "Get" else self.upload_limit)

    def set_rate_limits(self, enabled, download=None, upload=None):
        """Turn the limits on or off and set them, in KB/s; they apply from the next batch."""
        download = self.download_limit if download is None else clamp_rate_limit(download)
        upload = self.upload_limit if upload is None else clamp_rate_limit(upload)
        if (enabled, download, upload) == (self.rate_limited, self.download_limit, self.upload_limit):
            return
        self.rate_limited, self.download_limit, self.upload_limit = enabled, download, upload
        self.config_dirty = True
        if enabled:
            note = " from the next file" if self.transfer_task else ""
            self.log(f"Transfers limited{note}: downloads to {download:,} KB/s, uploads to {upload:,} KB/s")
        else:
            self.log("Transfer rates are no longer limited" + (" from the next file" if self.transfer_task else ""))

    def set_verify(self, enabled):
        if enabled == self.verify:
            return
        self.verify, self.config_dirty = enabled, True
        if enabled:
            self.log("Files will be checked with SHA-256 after each transfer"
                     + ("" if not self.direct else "; checks need an SSH connection"))
        else:
            for job in self.queue:
                if job.verified == "Waiting" and not job.move:
                    job.verified = ""
            self.log("Files will no longer be checked after transfer"
                     + ("; moved files still are" if any(job.move for job in self.queue) else ""))

    def set_compress(self, enabled):
        if enabled == self.compress:
            return
        self.compress, self.config_dirty = enabled, True
        self.log(f"Files of {file_size(MIN_SIZE)} or more will be compressed when both sides have zstd or lz4 "
                 "and it makes them smaller" if enabled else "Files will be sent uncompressed")

    def skip_checks(self, reason):
        """Give up on checks not yet started, as when the session that would run them is gone."""
        waiting = [job for job in self.queue if job.verified == "Waiting"]
        for job in waiting:
            job.verified = "Not checked"
        moves = [job for job in waiting if job.move]
        if moves:
            count = moves[0].name if len(moves) == 1 else f"{len(moves)} files"
            self.log(f"Kept the original{'s' * (len(moves) != 1)} of {count}: moves need a checked copy")
        if waiting:
            count = waiting[0].name if len(waiting) == 1 else f"{len(waiting)} files"
            self.log(f"{reason}; {count} not checked" if reason == "Checks cancelled"
                     else f"{reason} {count} could be checked")

    def poll_verification(self, start_next=True):
        """Collect finished checks and start the next group of waiting ones."""
        if self.verify_task and self.verify_task.done():
            jobs, self.verify_jobs = self.verify_jobs, []
            try:
                results = self.verify_task.result()
            except (OSError, ValueError, RuntimeError) as error:
                for job in jobs:
                    job.verified = "Not checked"
                if any(job.move for job in jobs):
                    self.log("Kept the originals of the files being moved: they could not be checked")
                count = jobs[0].name if len(jobs) == 1 else f"{len(jobs)} files"
                if self.verify_cancel.is_set():
                    self.log(f"Stopped checking {count}")
                else:
                    self.log(f"Could not check {count}: {str(error).splitlines()[0] if str(error) else error}",
                             str(error))
            else:
                for result in results:
                    self.record_check(*result)
                self.remove_originals([job for job in jobs if job.move and job.verified == "Verified"])
            self.verify_task = None
        self.poll_moves()
        if not start_next or self.verify_task or self.managed is None or self.starting:
            return
        group, size = [], 0
        for job in self.queue:
            if job.verified == "Waiting":
                size += len(os.fsencode(job.remote)) + 3
                if group and (len(group) >= VERIFY_FILES or size > VERIFY_NAME_BYTES):
                    break
                group.append(job)
        if not group:
            return
        self.verify_cancel.clear()
        for job in group:
            job.verified = "Checking"
        self.verify_jobs = group
        self.verify_task = self.verifier.submit(verify_files, self.managed, group, self.verify_cancel)

    def record_check(self, job, local, remote, problem):
        if problem or remote is None:
            job.verified = "Not checked"
            side = "the server's copy" if job.direction == "Put" else "the original on the server"
            self.log(f"Could not check {job.name}: {problem or f'could not read {side}'}")
        elif local == remote:
            job.verified = "Verified"
            self.log(f"Verified {job.name}: SHA-256 {local}")
        else:
            job.verified = "Mismatch"
            self.log(f"Checksum mismatch for {job.name}: the copies differ",
                     f"Local  {job.local}: {local}\nRemote {job.remote}: {remote}\n"
                     "The file may have changed during the transfer, or the copy is damaged. "
                     "Delete the copy and transfer it again.")
        if job.move and job.verified != "Verified":
            self.log(f"Kept the original of {job.name}: the copy was not confirmed, so it was not moved")

    def move_source(self, job):
        """Where a moved file came from: the remote path of a download, the local one of an upload."""
        return job.remote if job.direction == "Get" else str(job.local)

    def emptied_folders(self, jobs):
        """Folders of moved folders that may be empty once these jobs' originals are gone,
        deepest first: each one's parents up to the moved folder, which is included."""
        folders = set()
        for job in jobs:
            if not job.move_root:
                continue
            path = PurePosixPath(self.move_source(job))
            root = PurePosixPath(job.move_root)
            current = path if job.entry.directory else path.parent
            while current.is_relative_to(root):
                folders.add(current)
                if current == root:
                    break
                current = current.parent
        return [str(folder) for folder in sorted(folders, key=lambda folder: len(folder.parts), reverse=True)]

    def remove_originals(self, jobs):
        """Delete what moved jobs were copied from: their copies have been checked, or for empty
        folders created. Emptied folders of a moved folder go too; anything still in one stays."""
        if not jobs:
            return
        for direction in ("Put", "Get"):
            group = [job for job in jobs if job.direction == direction]
            if not group:
                continue
            files = [self.move_source(job) for job in group if not job.entry.directory]
            folders = self.emptied_folders(group)
            if direction == "Put":
                failed = []
                for job, path in [(job, self.move_source(job)) for job in group if not job.entry.directory]:
                    try:
                        os.unlink(path)
                    except FileNotFoundError:
                        pass
                    except OSError as error:
                        failed.append(f"{path}: {error.strerror or error}")
                for folder in folders:
                    try:
                        os.rmdir(folder)
                    except OSError:
                        pass    # not empty: something in it was not moved
                self.report_moved(group, failed)
                self.local_changed = True
            elif self.managed is not None:
                task = self.verifier.submit(self.managed.remove_moved, files, folders, self.verify_cancel)
                self.move_tasks.append((task, group))
            else:
                self.log("Kept the originals of the moved files: the SSH connection is gone")

    def poll_moves(self):
        for task, jobs in [item for item in self.move_tasks if item[0].done()]:
            self.move_tasks.remove((task, jobs))
            try:
                failed = task.result()
            except (OSError, ValueError, RuntimeError) as error:
                self.log(f"Could not delete the originals of the moved files: {error}", str(error))
                continue
            self.report_moved(jobs, [f"{path}: could not delete it" for path in failed])
            self.refresh_needed = True

    def report_moved(self, jobs, failed):
        files = [job for job in jobs if not job.entry.directory]
        for problem in failed:
            self.log(f"Moved file kept on its side too: {problem}")
        moved = len(files) - len(failed)
        if moved > 0:
            where = "server" if jobs[0].direction == "Get" else "local folder"
            self.log(f"Moved {files[0].name if moved == len(files) == 1 else f'{moved} files'}: "
                     f"the original{'s' * (moved != 1)} on the {where} deleted after checking")

    def finish_job(self, job, details=""):
        job.end("Done")
        if (self.verify or job.move) and not job.entry.directory:
            job.verified = "Waiting" if self.managed is not None else "Not checked"
            if self.managed is None:
                self.log(f"Could not check {job.name}: shared-file servers offer no way to check files")
        if job.move and job.entry.directory:
            self.remove_originals([job])    # an empty folder, now made on the other side
        if job.entry.directory:
            self.log(f"Created folder {job.destination}")
        else:
            verb = "Downloaded" if job.direction == "Get" else "Uploaded"
            job.record(job.entry.size)
            elapsed = job.elapsed = time.monotonic() - job.started
            sent = job.entry.size - job.resumed
            job.average = sent / elapsed if elapsed > 0 else None
            speed = f", {transfer_rate(job.average)} average" if job.average else ""
            packed = f"; {job.compression}" if job.compression else ""
            if job.resumed:
                packed += f"; resumed after {file_size(job.resumed)} kept earlier"
            self.log(f"{verb} {job.name} to {job.destination} "
                     f"({file_size(sent)} in {duration(elapsed)}{speed}{packed})", details)
        # The panes are read again from poll_tasks, at most once a second while files keep landing.
        if job.direction == "Get":
            self.local_changed = True
        elif self.shows_new_remote_entry(job.remote):
            self.refresh_needed = True
        if job is self.active_transfer:
            self.active_transfer = None

    def fail_job(self, job, error):
        summary = str(error).splitlines()[0] if str(error) else "Unknown error"
        job.end("Cancelled" if self.cancel.is_set() else "Failed", summary)
        self.log(f"{job.status} {job.direction} {job.name}: {summary}", str(error))
        if job is self.active_transfer:
            self.active_transfer = None

    def start_job(self, job, quiet=False):
        job.status = "Receiving" if job.direction == "Get" else "Sending"
        self.active_transfer = job
        if not job.entry.directory and not quiet:
            self.log(f"{job.direction} {job.name} → {job.destination}")
            job.begin()

    def create_local_folders(self, job):
        """Run Get jobs that only create a local folder, which is instant; return the next job."""
        while job is not None and job.entry.directory and job.direction == "Get":
            try:
                job.local.mkdir(parents=True, exist_ok=True)
                job.end("Done")
                self.log(f"Created folder {job.local}")
                if job.move:
                    self.remove_originals([job])
            except OSError as error:
                job.end("Failed", f"Could not create the folder: {error.strerror or error}")
                self.log(f"Could not create folder {job.local}: {error.strerror or error}")
            self.scan_local(self.local_dir)
            job = self.next_job()
        return job

    def batch_events(self):
        """Handle what the download batch has reported, answering its requests for the next file."""
        while self.batch is not None:
            try:
                event = self.batch.events.get_nowait()
            except queues.Empty:
                return
            if event[0] == "done":
                self.finish_job(event[1], event[2])
            elif event[0] == "failed":
                self.fail_job(event[1], event[2])
            elif event[0] == "log":
                self.log(event[1])
            elif event[0] == "need" and any(expansion.rush for expansion in self.expansions):
                self.batch.requests.put(None)   # end the batch so the folder sent "now" goes next
            elif event[0] == "need" and self.batch.stream:
                jobs = self.stream_jobs(self.batch.direction) if self.queue_running and not self.cancel.is_set() else []
                self.batch.requests.put(jobs or None)
            elif event[0] == "need":
                job = None
                if self.queue_running and not self.cancel.is_set():
                    job = self.create_local_folders(self.next_job())
                    # Only files this batch's server was started for; anything else ends the batch,
                    # and the queue carries on with it in priority order.
                    if job is not None and (job.direction != self.batch.direction or not batchable(job)
                                            or batch_key(job) not in self.batch.allowed
                                            or self.streams(job)):
                        job = None
                if job is not None:
                    self.start_job(job)
                self.batch.requests.put(job)

    def streams(self, job):
        """Whether job goes by tar stream over SSH rather than by Tsunami."""
        return self.streaming and self.managed is not None and not self.direct and streamable(job)

    def stream_jobs(self, direction, first=None):
        """Start the next small files in priority order for one tar stream, stopping at any that
        must go another way, so the queue's order holds."""
        jobs, size, names = [], 0, 0
        job = first
        while len(jobs) < STREAM_FILES:
            if job is None:
                job = self.create_local_folders(self.next_job())
            if job is None or job.direction != direction or not self.streams(job):
                break
            if jobs and (size + job.entry.size > STREAM_BYTES or names + name_bytes(job) > STREAM_NAME_BYTES):
                break
            size, names = size + job.entry.size, names + name_bytes(job)
            self.start_job(job, quiet=True)
            jobs.append(job)
            job = None
        return jobs

    def start_stream(self, first):
        if not getattr(self.managed, "stream_noted", False):
            self.managed.stream_noted = True
            self.log(f"Sending files under {file_size(STREAM_MAX_SIZE)} over the SSH connection, "
                     f"up to {STREAM_FILES} at a time")
        jobs = self.stream_jobs(first.direction, first)
        self.batch = TransferBatch(jobs, frozenset(), self.wake, stream=True)
        self.transfer_task = self.worker.submit(
            run_streams, self.managed, self.batch, self.cancel,
            download_stream if first.direction == "Get" else upload_stream)

    def start_batch(self, first):
        """Start transferring first, along with the queued files in its direction that may follow it."""
        if self.streams(first):
            self.start_stream(first)
            return
        key = batch_key(first)
        allowed, size = {key: None}, len(os.fsencode(key))
        waiting = sorted((job for job in self.queue if job.status == "Queued" and job.direction == first.direction
                          and batchable(job) and not self.streams(job) and job is not first),
                         key=lambda job: -job.priority)
        for job in waiting:
            key = batch_key(job)
            if key in allowed:
                continue
            size += len(os.fsencode(key)) + 3
            if len(allowed) >= BATCH_FILES or size > BATCH_NAME_BYTES:
                break
            allowed[key] = None
        self.batch = TransferBatch(first, frozenset(allowed), self.wake, self.compress and not self.direct)
        self.batch.resumes = self.resumes
        self.batch.max_rate = self.rate_cap(first.direction)
        self.start_job(first)
        if first.direction == "Get":
            self.transfer_task = self.submit_transfer(download_batch, self.client, self.managed, self.batch,
                                                      self.cancel)
        else:
            self.transfer_task = self.submit_transfer(upload_batch, self.managed, self.batch, self.local_server,
                                                      self.cancel)

    def poll_tasks(self, start_next=True):
        self.finish_browse()
        self.finish_expansions()
        self.poll_verification(start_next)
        self.batch_events()
        if self.transfer_task and self.transfer_task.done():
            self.batch_events()   # anything reported just before the batch finished
            job = self.active_transfer
            # Every job still marked as running belongs to the task that just ended.
            running = [other for other in self.queue if other.status in ("Receiving", "Sending")]
            try:
                details = self.transfer_task.result()
                if self.batch is None and job is not None:
                    self.finish_job(job, details)
            except StreamUnavailable as reason:
                self.streaming = False
                for other in running:
                    other.status, other.done = "Queued", 0
                self.log(f"Sending small files by Tsunami instead: {reason}")
            except Reconnected as error:
                self.resume_after_reconnect(running, error)
            except (OSError, ValueError, RuntimeError) as error:
                if len(running) == 1:
                    self.fail_job(running[0], error)
                elif running:
                    status = "Cancelled" if self.cancel.is_set() else "Failed"
                    for other in running:
                        other.end(status, "Cancelled" if status == "Cancelled"
                                  else str(error) or "Unknown error")
                    if status == "Cancelled":
                        self.log(f"Cancelled {len(running)} transfers")
                    else:
                        summary = str(error).splitlines()[0] if str(error) else "Unknown error"
                        self.log(f"Failed {len(running)} transfers: {summary}", str(error))
                elif self.batch is not None:
                    self.log(f"{'Download' if self.batch.direction == 'Get' else 'Upload'} batch stopped: {str(error).splitlines()[0] if str(error) else error}",
                             str(error))
            self.transfer_task = self.active_transfer = self.batch = None

        now = time.monotonic()
        if self.local_changed and (self.transfer_task is None or now - self.local_scanned >= 1.0):
            self.local_changed, self.local_scanned = False, now
            self.scan_local(self.local_dir)
        if not start_next:
            return
        if (self.refresh_needed and not self.browse_task
                and (self.transfer_task is None or now - self.remote_refreshed >= 2.0)):
            self.refresh_needed, self.remote_refreshed = False, now
            self.list_remote()
        if self.transfer_task or not self.queue_running:
            return
        if any(expansion.rush for expansion in self.expansions):
            return  # a folder sent "now" is still being listed; its files go first
        job = self.create_local_folders(self.next_job())
        if job is None:
            return
        self.cancel.clear()
        if self.managed is not None and batchable(job):
            self.start_batch(job)
            return
        self.start_job(job)
        if job.entry.directory:
            self.transfer_task = self.submit_transfer(self.managed.make_directories, job.remote, self.cancel)
        elif job.direction == "Get":
            self.transfer_task = self.submit_transfer(
                download_file, self.client, job, self.host, self.port, self.cancel, job.record,
                self.rate_cap("Get"))
        else:
            self.transfer_task = self.submit_transfer(
                self.managed.upload, job.local, PurePosixPath(job.remote),
                job.entry.size, self.local_server, self.cancel, job.record)

    def submit_transfer(self, action, *arguments):
        """Run a transfer on the worker; over SSH, one the lost connection stopped ends in
        Reconnected once a new login has replaced the connection (see resume_after_reconnect)."""
        if self.managed is None:
            return self.worker.submit(action, *arguments)
        return self.worker.submit(self.managed.guarded, self.cancel, action, *arguments)

    def resume_after_reconnect(self, running, error):
        """Queue again the transfers the SSH connection was lost under, now that it is back;
        a partial file kept is carried on from. A transfer that keeps losing it fails."""
        again = [job for job in running if job.reconnects < MAX_RECONNECTS]
        for job in running:
            if job.reconnects < MAX_RECONNECTS:
                job.reconnects += 1
                job.status, job.done, job.note = "Queued", 0, ""
            else:
                self.fail_job(job, f"The SSH connection was lost {MAX_RECONNECTS + 1} times during "
                                   f"the transfer: {error}")
        names = again[0].name if len(again) == 1 else f"{len(again)} transfers"
        self.log(f"The SSH connection to {self.ssh_target} was lost and has been opened again"
                 + (f"; resuming {names}" if again else ""), str(error))

    def next_job(self):
        """The queued job with the highest priority; the earliest queued among equals. Files
        queued with "now" go before all others."""
        waiting = [(job.rush, job.priority, -index, job) for index, job in enumerate(self.queue)
                   if job.status == "Queued"]
        return max(waiting, key=lambda item: item[:3])[3] if waiting else None

    def set_priority(self, jobs, priority):
        """Set the priority of queued jobs; ones already started or finished are left alone."""
        changed = [job for job in jobs if job.status == "Queued" and (job.priority != priority or job.rush)]
        for job in changed:
            job.priority, job.rush = priority, False   # an explicit priority replaces "now"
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
            job.verified = job.note = job.compression = job.error = ""
            job.rush = False
        if again:
            self.log(f"Queued {again[0].name if len(again) == 1 else f'{len(again)} files'} again")

    def remove_jobs(self, jobs):
        """Remove jobs from the queue; transfers in progress are left alone."""
        removable = {id(job) for job in jobs
                     if job is not self.active_transfer and job.status not in ("Receiving", "Sending")}
        removed = [job for job in self.queue if id(job) in removable]
        self.queue[:] = [job for job in self.queue if id(job) not in removable]
        self.forget_kept([job for job in removed if job.kept])
        if removed:
            where = "the queue" if all(job.status == "Queued" for job in removed) else "the list"
            self.log(f"Removed {len(removed)} item{'s' * (len(removed) != 1)} from {where}")

    def forget_kept(self, jobs):
        """Remove the partial files of stopped transfers that are no longer wanted."""
        if not jobs or self.managed is None:
            return
        session = self.managed
        for job in jobs:
            self.resumes.drop(resume_key(session, job))
            job.kept = 0
        downloads = [partial_name(job.local) for job in jobs if job.direction == "Get"]
        uploads = [remote_partial(job) for job in jobs if job.direction == "Put"]
        for path in downloads:
            try:
                os.unlink(path)
            except OSError:
                pass
        if uploads:
            # Over SSH, so off the main thread.
            threading.Thread(target=lambda: [session.remove_quietly(path) for path in uploads], daemon=True).start()
        self.log(f"Removed the kept part{'s' * (len(jobs) != 1)} of {jobs[0].name if len(jobs) == 1 else f'{len(jobs)} files'}")

    def clear_finished(self, statuses=("Done", "Failed", "Cancelled")):
        self.remove_jobs([job for job in self.queue if job.status in statuses])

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

    def transfer_now(self, from_remote, entries):
        """Queue entries ahead of everything waiting and make sure the queue runs. A transfer
        already under way finishes first; these go right after it."""
        entries = [entry for entry in entries if entry is not None and entry.name != ".."]
        if not entries:
            self.log("Select a file or folder to transfer")
            return
        for entry in entries:
            self.enqueue(from_remote, entry, rush=True)
        if (any(job.rush and job.status == "Queued" for job in self.queue)
                or any(expansion.rush for expansion in self.expansions)):
            self.set_queue_running(True)

    def enqueue(self, from_remote, entry, rush=False, move=False):
        """Queue a file or folder to copy to the other side; with move, the original is deleted
        once the copy is checked with SHA-256 and matches."""
        if entry is None or entry.name == "..":
            self.log("Select a file or folder to transfer")
            return
        if move and (self.direct or not self.managed or self.starting):
            self.log("Moving needs an SSH connection, to check each copy before the original is deleted")
            return
        if move and not from_remote and os.path.islink(self.local_dir / entry.name):
            self.log(f"Not moving {entry.name}: it is a link; copy it instead")
            return
        if entry.directory:
            self.enqueue_folder(from_remote, entry, rush, move)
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
            job = Transfer(direction, entry, local, remote, priority=len(PRIORITIES) - 1 if rush else NORMAL_PRIORITY,
                           rush=rush, move=move)
            if self.add_job(job):
                self.log(f"Queued {'move' if move else direction} {entry.name}" + (" to go next" if rush else ""))
        except ValueError as error:
            self.log(str(error))

    def add_job(self, job):
        """Queue a job; False if its destination is already queued. ValueError if it cannot be sent."""
        if self.managed and not job.entry.directory:
            transfer_name(job.entry.name)
        active = ("Queued", "Receiving", "Sending")
        same = next((item for item in self.queue if item.direction == job.direction
                     and item.destination == job.destination and item.status in active), None)
        if same is not None:
            if job.rush and same.status == "Queued":
                # Asked for now while already waiting: move the queued one up instead.
                same.rush, same.priority = True, job.priority
                if not job.label:
                    self.log(f"Moved {same.name} to the front of the queue")
            elif not job.label:
                self.log(f"Destination already queued: {job.destination}")
            return False
        self.queue.append(job)
        return True

    def enqueue_folder(self, from_remote, entry, rush=False, move=False):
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
        self.expansions.append(Expansion(task, "Get" if from_remote else "Put", entry.name, local, remote, rush,
                                         move))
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
                added = self.add_job(Transfer(expansion.direction, entry, local, str(remote), label=label,
                                              priority=len(PRIORITIES) - 1 if expansion.rush else NORMAL_PRIORITY,
                                              rush=expansion.rush, move=expansion.move,
                                              move_root=str(expansion.remote if download else expansion.local)
                                              if expansion.move else ""))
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
        verb = "move" if expansion.move else "download" if download else "upload"
        summary = f"Queued {queued} file{'s' * (queued != 1)} from {expansion.name} to {verb}"
        details = "\n".join([*(f"Skipped link or special file: {path}" for path in tree.skipped),
                              *(f"Skipped (name not supported by Tsunami): {path}" for path in unsendable)])
        self.log(summary + "".join(f"; {note}" for note in notes if note), details)

def handle_termination(signum, frame):
    raise KeyboardInterrupt


class ShowVersion(argparse.Action):
    """--version: the version and build number of the programs this copy uploads to servers.
    The build number counts git commits, so of two copies the one with the higher is newer."""
    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs=0, default=argparse.SUPPRESS, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        from tsunami_release import local_version
        manifest = local_version()
        print(f"tsunami-ng {manifest.version} build {manifest.build} ({manifest.commit})"
              if manifest else "tsunami-ng: unsigned build, no build number")
        parser.exit()


def add_program_options(parser):
    parser.add_argument("--version", action=ShowVersion, help="show the version and build number, and exit")
    parser.add_argument("--client", help="path to the built tsunami client")
    parser.add_argument("--server-binary", type=Path, help="local Linux tsunamid binary to upload")
    parser.add_argument("--remote-client-binary", type=Path, help="local Linux tsunami receiver to upload")
    parser.add_argument("--debug", nargs="?", const="1", metavar="FILE",
                        help=f"write a debug log, to FILE or {tsunami_debug.default_path()} "
                             f"(also: {tsunami_debug.ENV}=1 or  {tsunami_debug.ENV}=FILE in the environment)")


def start_debug(args, role):
    """The debug log, if --debug or TSUNAMI_NG_DEBUG asks for it."""
    return tsunami_debug.enable(args.debug, role) if args.debug else tsunami_debug.setup(role)


def find_programs(parser, args):
    """The transfer programs: local receiver, local sender, then the sender and receiver to upload."""
    root = Path(__file__).resolve().parent
    # Built by make -f Makefile.tui. Programs of the same name elsewhere on the PATH may
    # be the original Tsunami, whose protocol these do not speak, so they are not used.
    exe = ".exe" if os.name == "nt" else ""
    adjacent = root / "bin" / f"tsunami{exe}"
    local_server = root / "bin" / f"tsunamid{exe}"
    # Statically linked copies, when built (make -f Makefile.tui remote), run on servers with
    # an older Linux than this one, so they are the ones uploaded.
    static = root / "remote"
    server_binary = (args.server_binary or (static / "tsunamid" if (static / "tsunamid").is_file()
                                            else local_server)).resolve()
    client = args.client or (str(adjacent) if adjacent.is_file() else None)
    if not client or not os.access(client, os.X_OK):
        parser.error("Build the transfer programs first (make -f Makefile.tui) or supply the client with --client")
    client_binary = (args.remote_client_binary or (static / "tsunami" if (static / "tsunami").is_file()
                                                   else Path(client))).resolve()
    return str(Path(client).resolve()), local_server, server_binary, client_binary


def launch_options(description, gui=False):
    parser = argparse.ArgumentParser(description=description)
    if gui:
        parser.add_argument("--toolkit", choices=TOOLKITS,
                            help="desktop interface toolkit (default: the saved choice, else auto, "
                                 "which picks Qt on KDE Plasma, LXQt and similar desktops)")
    add_program_options(parser)
    parser.add_argument("--direct", action="store_true",
                        help="connect directly to an already-running Tsunami server")
    args = parser.parse_args()
    start_debug(args, "gui" if gui else "tui")
    client, local_server, server_binary, client_binary = find_programs(parser, args)
    config_dir = Path.home() / ".config" / "tsunami-ng"
    try:
        private_folder(config_dir)
    except OSError as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    return parser, (client, config_dir, local_server, server_binary, client_binary, args.direct)
