"""Small files over the SSH connection, many to a tar stream.

A Tsunami transfer costs a few round trips before any data moves, which dominates for small
files. Here each group of small files is one tar stream through the SSH session that is
already open, so a thousand small files cost a handful of round trips instead of thousands.

The rules match the Tsunami batches: a destination that exists is never replaced, each file is
written beside its destination under a temporary name and linked into place only once it is
complete, missing folders are created, and each file succeeds or fails on its own.
"""
from contextlib import contextmanager
import os
from pathlib import Path, PurePosixPath
import secrets
import shlex
import subprocess
import tarfile
import tempfile
import threading
import time

from tsunami_platform import capture

STREAM_MAX_SIZE = 8 << 20       # files smaller than this go by tar stream instead of Tsunami
STREAM_FILES = 128              # most files in one stream
STREAM_BYTES = 32 << 20         # and the most bytes of their data
STREAM_NAME_BYTES = 60000       # and of their names on the remote command line, below Linux's 128 KiB

CHECK_TAR = "command -v tar >/dev/null 2>&1 && echo yes"


def streamable(job):
    """Whether a queued job is a small file that can go by tar stream."""
    return (not job.entry.directory and job.entry.size < STREAM_MAX_SIZE
            and not any(mark in path for path in (str(job.local), job.remote) for mark in "\r\n"))


def name_bytes(job):
    """Command line bytes a job takes; an upload script names each remote path three times."""
    return 3 * len(os.fsencode(job.remote)) + 64


class StreamUnavailable(Exception):
    """The server cannot take part in tar streams, so small files go by Tsunami."""


@contextmanager
def killed_on_cancel(process, cancel):
    """Kill process as soon as cancel is set, so blocking reads and writes on its pipes end."""
    finished = threading.Event()

    def watch():
        while not finished.wait(0.1):
            if cancel.is_set():
                if process.poll() is None:
                    process.kill()
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield
    finally:
        finished.set()
        watcher.join()


def run_streams(session, batch, cancel, transfer):
    """Send batch.first, a list of jobs, then each list the main thread hands over, until it hands over None."""
    if not session.can_stream(cancel):
        raise StreamUnavailable("the server has no tar command")
    jobs = batch.first
    while jobs:
        transfer(session, jobs, batch, cancel)
        jobs = batch.next_job(cancel)


def stderr_for(text, name):
    """The diagnostic lines that mention name, or all of them."""
    lines = [line for line in text.splitlines() if name in line]
    return "\n".join(lines) or text


def read_errors(stream):
    stream.seek(0)
    return os.fsdecode(stream.read()[-16384:]).strip()


# ---------------------------------------------------------------------------------------------
# Downloads


def member_name(remote):
    """The name tar gives a remote path archived from /."""
    return str(PurePosixPath(remote).relative_to("/"))


def install_download(job, data, cancel):
    """Write one received file beside its destination and link it into place."""
    if os.path.lexists(job.local):
        raise FileExistsError(f"Destination already exists: {job.local}")
    job.local.parent.mkdir(parents=True, exist_ok=True)
    handle, staging = tempfile.mkstemp(prefix=".tsunami-ng-", dir=job.local.parent)
    try:
        written = 0
        with os.fdopen(handle, "wb") as output:
            while chunk := data.read(1 << 20):
                if cancel.is_set():
                    raise RuntimeError("Cancelled")
                output.write(chunk)
                written += len(chunk)
                job.record(written)
        if written != job.entry.size:
            raise OSError("Downloaded size differs from the queued size. Refresh and try again.")
        os.link(staging, job.local)
    finally:
        os.unlink(staging)


def download_stream(session, jobs, batch, cancel):
    """Fetch jobs with one remote tar, reporting each file as it lands."""
    wanted = {}
    for job in jobs:
        wanted.setdefault(member_name(job.remote), []).append(job)
    # tar dereferences links (-h) as the Tsunami server does; cd / keeps names relative.
    script = "cd / && exec tar -chf - -- " + " ".join(shlex.quote(name) for name in wanted)
    received = {}   # member name -> local file, for hard links tar sends as references
    broken = None
    with capture() as errors, subprocess.Popen(
            session.ssh(script), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors) as process, \
            killed_on_cancel(process, cancel):
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|", errorlevel=0) as archive:
                for member in archive:
                    for job in wanted.pop(member.name, ()):
                        job.begin()
                        try:
                            if member.isfile():
                                install_download(job, archive.extractfile(member), cancel)
                            elif member.islnk() and member.linkname in received:
                                with open(received[member.linkname], "rb") as data:
                                    install_download(job, data, cancel)
                            else:
                                raise OSError("Not a regular file on the server")
                        except OSError as error:
                            batch.report("failed", job, error)
                        else:
                            received.setdefault(member.name, job.local)
                            batch.report("done", job, "")
        except (tarfile.TarError, OSError) as error:
            broken = error
        if process.poll() is None:
            process.stdout.close()
        process.wait()
        if cancel.is_set():
            raise RuntimeError("Cancelled")
        problems = read_errors(errors)
        if process.returncode == 255:
            raise RuntimeError(problems or f"SSH connection failed: {broken}")
        for name, waiting in wanted.items():
            reason = (stderr_for(problems, name).replace(name, "/" + name) if problems
                      else f"The server did not send it ({broken})")
            for job in waiting:
                batch.report("failed", job, OSError(reason))


# ---------------------------------------------------------------------------------------------
# Uploads

UPLOAD_SCRIPT = r"""
put() {
  if [ -z "$whole" ]; then
    # tar stopped early, so only files of the right size are complete.
    if [ ! -f "$1" ]; then printf 'MISSING %s\n' "$4"; return; fi
    n=$(wc -c < "$1" | tr -d ' ')
    if [ "$n" != "$3" ]; then printf 'SHORT %s\n' "$4"; return; fi
  fi
  printf 'TRY %s\n' "$4" || exit 1
  if ln "$1" "$2" 2>/dev/null; then printf 'DONE %s\n' "$4"
  elif [ -e "$2" ] || [ -L "$2" ]; then printf 'EXISTS %s\n' "$4"
  else printf 'FAILED %s\n' "$4"; fi
}
trap 'rm -f @STAGES@' EXIT
trap 'exit 1' HUP INT TERM PIPE
cd / || exit 1
whole=
tar -xf - && whole=1
@PUTS@
"""


def upload_script(entries):
    """The remote side of an upload stream: unpack beside each destination, then link into place;
    the staged names are removed when it ends. Files only link while the output is still read,
    so a cancelled stream installs nothing more."""
    stages = " ".join(shlex.quote(stage) for stage, _, _ in entries)
    puts = "\n".join(f"put {shlex.quote(stage)} {shlex.quote(destination)} {size} {index}"
                     for index, (stage, destination, size) in enumerate(entries))
    return UPLOAD_SCRIPT.replace("@STAGES@", stages).replace("@PUTS@", puts)


def upload_stream(session, jobs, batch, cancel):
    """Send jobs to the server in one tar stream; the server reports each file once it is in place."""
    token = secrets.token_hex(6)
    entries = []
    for index, job in enumerate(jobs):
        destination = PurePosixPath(job.remote)
        stage = destination.parent / f".tsunami-ng-s.{token}.{index}"
        entries.append((str(stage), str(destination), job.entry.size))
    outcome = {}
    sent = set()
    with capture() as errors, subprocess.Popen(
            session.ssh(upload_script(entries)), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors) as process, killed_on_cancel(process, cancel):
        try:
            with tarfile.open(fileobj=process.stdin, mode="w|", format=tarfile.PAX_FORMAT) as archive:
                now = time.time()
                for index, job in enumerate(jobs):
                    job.begin()
                    try:
                        with open(job.local, "rb") as source:
                            mode = os.fstat(source.fileno()).st_mode
                            data = source.read(job.entry.size + 1)
                        if len(data) != job.entry.size:
                            raise OSError("Local file size changed after it was queued")
                    except OSError as error:
                        outcome[index] = error
                        continue
                    info = tarfile.TarInfo(str(PurePosixPath(entries[index][0]).relative_to("/")))
                    info.size, info.mode, info.mtime = len(data), mode & 0o777, now
                    archive.addfile(info, _Bytes(data))
                    job.record(len(data))
                    sent.add(index)
        except OSError:
            pass    # the server stopped reading; its output and exit status say why
        try:
            process.stdin.close()
        except OSError:
            pass
        results = process.stdout.read().decode(errors="replace").splitlines()
        process.wait()
        if cancel.is_set():
            raise RuntimeError("Cancelled")
        problems = read_errors(errors)
        if process.returncode == 255:
            raise RuntimeError(problems or "SSH connection failed")
    for line in results:
        word, _, index = line.partition(" ")
        # A file's last line counts: TRY, then how linking went. Files never sent keep their local error.
        if index.isdigit() and int(index) < len(jobs) and not isinstance(outcome.get(int(index)), OSError):
            outcome[int(index)] = word
    for index, job in enumerate(jobs):
        result = outcome.get(index)
        if result == "DONE":
            batch.report("done", job, "")
            continue
        if isinstance(result, OSError):
            error = result
        elif result == "EXISTS":
            error = FileExistsError(f"Destination already exists: {job.remote}")
        elif result == "FAILED":
            error = OSError(f"Could not create {job.remote}; check that the folder is writable")
        else:
            stage = entries[index][0]
            reason = (stderr_for(problems, PurePosixPath(stage).name).replace(stage[1:], job.remote)
                      if problems else "")
            error = OSError(reason or ("The server did not finish receiving it" if index in sent
                                       else "It was not sent"))
        batch.report("failed", job, error)


class _Bytes:
    """A minimal file object over bytes for tarfile.addfile."""

    def __init__(self, data):
        self.data, self.offset = memoryview(data), 0

    def read(self, size=-1):
        end = len(self.data) if size is None or size < 0 else self.offset + size
        chunk = self.data[self.offset:end]
        self.offset += len(chunk)
        return bytes(chunk)
