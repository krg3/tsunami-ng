"""Browse and provision a Tsunami peer over a managed OpenSSH connection."""
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import socket
import shlex
import shutil
import subprocess
import tempfile
from threading import Event, Lock
import time

import tsunami_debug
from tsunami_platform import WINDOWS, TEMP_ROOT, capture, new_group, pread, private_folder, stop_group, wait_readable
from tsunami_compress import (REMOTE_TOOLS, Skipped, remote_compress_script, remote_install_script)
from tsunami_release import MANIFEST, PROGRAMS, SIGNATURE, ReleaseError, candidates, check_newer, load_release
from tsunami_sftp import SftpSession, list_directory, walk_directory
from tsunami_stream import CHECK_TAR

# The ssh and sftp commands: OpenSSH's own, except on Windows, whose OpenSSH cannot share a
# login between commands, where tsunami_sshmux stands in for them (also wherever
# TSUNAMI_NG_SSHMUX=1, which the tests use).
if WINDOWS or os.environ.get("TSUNAMI_NG_SSHMUX") == "1":
    from tsunami_sshmux import command as _mux_command
    SSH, SFTP = _mux_command("ssh"), _mux_command("sftp")
else:
    SSH, SFTP = ["ssh"], ["sftp"]

WORK_MARKER = b"TSUNAMI-NG-WORK "


PROGRESS_MARKER = b"TSUNAMI-NG-PROGRESS "
# Lines a script's answer is read from. Anything else on its output is ignored, such as what a
# server's shell startup files (~/.bashrc and the like) print on every SSH command.
ANSWER_MARKER = "TSUNAMI-NG-ANSWER "


def posix_shell(script):
    """A command running script with sh, whatever the account's login shell, which is what
    the server's SSH runs a command with. The scripts here are written for sh, and other
    shells read them otherwise: zsh, for one, stops at a pattern no file matches ("no
    matches found"), where sh leaves it as written for the script to test."""
    return f"exec sh -c {shlex.quote(script)}"


def answers(output):
    """The lines of a script's output marked as its answer, without the marker."""
    return [line[len(ANSWER_MARKER):] for line in os.fsdecode(output).splitlines()
            if line.startswith(ANSWER_MARKER)]


def unexpected(output, limit=300):
    """Output that was not an answer, to show in an error."""
    text = "\n".join(line for line in os.fsdecode(output).splitlines()
                     if not line.startswith(ANSWER_MARKER)).strip()
    return text[:limit] + ("…" if len(text) > limit else "")
RECEIVER_MARKER = b"TSUNAMI-NG-RECEIVER "


def progress_line(line):
    """(bytes done, file size) from a client progress line, or None for any other line."""
    if not line.startswith(PROGRESS_MARKER):
        return None
    try:
        done, total = (int(value) for value in line[len(PROGRESS_MARKER):].split())
    except ValueError:
        return None
    return done, total


def without_progress(text):
    return b"\n".join(line for line in text.split(b"\n") if not line.startswith(PROGRESS_MARKER))


def report(process, output, errors):
    """A finished command's output, for the debug log: all of it when the command failed."""
    if tsunami_debug.path():
        level = tsunami_debug.logging.INFO if process.returncode else tsunami_debug.logging.DEBUG
        tsunami_debug.log.log(level, "pid %s ended with status %s\n  output: %s\n  errors: %s", process.pid,
                              process.returncode, tsunami_debug.output(output), tsunami_debug.output(errors))


def run_client(args, cancel, *, cwd=None, timeout=None, env=None, input_data=None, progress=None):
    """Run a command and return (stdout, stderr text). If progress is given, it is
    called with (done, total) for each progress line on stderr as it arrives."""
    if progress is not None:
        return stream_client(args, cancel, progress, cwd=cwd, timeout=timeout, env=env)
    if cancel.is_set():
        raise RuntimeError("Cancelled")
    deadline = None if timeout is None else time.monotonic() + timeout
    stdin = subprocess.PIPE if input_data is not None else subprocess.DEVNULL
    with subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=stdin, env=env) as process:
        while True:
            try:
                output, errors = process.communicate(input_data, timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                input_data = None
                if cancel.is_set() or (deadline is not None and time.monotonic() >= deadline):
                    process.kill()
                    process.communicate()
                    message = "Cancelled" if cancel.is_set() else "Operation timed out"
                    raise RuntimeError(message) from None
        diagnostics = os.fsdecode(errors).strip()
        report(process, output, diagnostics)
        if process.returncode:
            raise RuntimeError(diagnostics or os.fsdecode(output).strip() or
                               f"{Path(args[0]).name} exited with status {process.returncode}")
        return output, diagnostics


def stream_client(args, cancel, progress, *, cwd=None, timeout=None, env=None):
    if cancel.is_set():
        raise RuntimeError("Cancelled")
    deadline = None if timeout is None else time.monotonic() + timeout
    output, errors, partial = bytearray(), bytearray(), b""
    with subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=subprocess.DEVNULL, env=env) as process:
        streams = [process.stdout, process.stderr]
        while streams:
            if cancel.is_set() or (deadline is not None and time.monotonic() >= deadline):
                process.kill()
                process.wait()
                raise RuntimeError("Cancelled" if cancel.is_set() else "Operation timed out")
            for stream in wait_readable(streams, 0.2):
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    streams.remove(stream)
                elif stream is process.stdout:
                    output.extend(chunk)
                else:
                    *lines, partial = (partial + chunk).split(b"\n")
                    for line in lines:
                        update = progress_line(line)
                        if update is None:
                            errors.extend(line + b"\n")
                        else:
                            progress(*update)
        errors.extend(without_progress(partial))
        process.wait()
    diagnostics = os.fsdecode(bytes(errors)).strip()
    report(process, output, diagnostics)
    if process.returncode:
        raise RuntimeError(diagnostics or os.fsdecode(bytes(output)).strip() or
                           f"{Path(args[0]).name} exited with status {process.returncode}")
    return bytes(output), diagnostics


def transfer_name(name):
    request = "./" + name
    if not name or "/" in name or name in (".", "..") or "\n" in name or "\r" in name:
        raise ValueError("Tsunami requires a filename without slashes or line breaks")
    if len(os.fsencode(request)) >= 1023:
        raise ValueError("Filename is too long for Tsunami")
    return request


# The programs run on a server, tsunami and tsunamid, are kept in ~/.tsunami-ng there, in a
# folder for each build named as tsunami_release names it (r<build>-<digest>). On the first
# connection to a server this process makes, the newest signed build there that is at least
# as new as ours is checked, by the SHA-256 of its programs, and used; if there is none, ours
# is uploaded. Every other build is then removed: only the latest is needed. Later connections
# to the same server only see that the build checked is still there.

CHECKED = {}    # (SSH target, SSH port) -> the folder of the build checked on that server

LIST_BUILDS = """
set -eu
umask 077
dir="$HOME/.tsunami-ng"
if [ -L "$dir" ]; then
    echo "Remote ~/.tsunami-ng is a symbolic link" >&2
    exit 1
fi
mkdir -p "$dir"
printf 'TSUNAMI-NG-ANSWER machine %s\\n' "$(uname -m)"
for entry in "$dir"/r[0-9]*-* "$dir"/u-*; do
    if [ -d "$entry" ] && [ ! -L "$entry" ]; then
        printf 'TSUNAMI-NG-ANSWER build %s\\n' "${entry##*/}"
    fi
done
"""


def build_check_script(name):
    """Prints "<program> <sha256>" for each program of the build in ~/.tsunami-ng/name, or
    "invalid" if it is missing, not executable or not a plain file."""
    return f"""
set -eu
dir="$HOME/.tsunami-ng/{name}"
if [ ! -d "$dir" ] || [ -L "$dir" ]; then echo 'TSUNAMI-NG-ANSWER invalid'; exit 0; fi
cd "$dir"
for program in {' '.join(PROGRAMS)}; do
    if [ ! -f "$program" ] || [ -L "$program" ] || [ ! -x "$program" ]; then echo 'TSUNAMI-NG-ANSWER invalid'; exit 0; fi
done
if command -v sha256sum >/dev/null 2>&1; then hash() {{ sha256sum < "$1"; }}
elif command -v shasum >/dev/null 2>&1; then hash() {{ shasum -a 256 < "$1"; }}
elif command -v openssl >/dev/null 2>&1; then hash() {{ openssl dgst -sha256 -r < "$1"; }}
else
    echo "The server has no sha256sum, shasum or openssl to check its Tsunami programs with" >&2
    exit 1
fi
for program in {' '.join(PROGRAMS)}; do
    printf 'TSUNAMI-NG-ANSWER %s %s\n' "$program" "$(hash "$program" | cut -c1-64)"
done
"""


def build_present_script(name):
    tests = " && ".join(f'[ -f "$dir/{p}" ] && [ ! -L "$dir/{p}" ] && [ -x "$dir/{p}" ]' for p in PROGRAMS)
    return f'dir="$HOME/.tsunami-ng/{name}"; if [ -d "$dir" ] && [ ! -L "$dir" ] && {tests}; then echo \'TSUNAMI-NG-ANSWER yes\'; fi'


def build_install_script(upload, name):
    """Move an uploaded build into place as ~/.tsunami-ng/name, replacing a damaged copy."""
    return f"""
set -eu
cd "$HOME/.tsunami-ng"
chmod 700 {upload} {' '.join(f'{upload}/{p}' for p in PROGRAMS)}
for file in {MANIFEST} {SIGNATURE}; do
    if [ -f {upload}/$file ]; then chmod 600 {upload}/$file; fi
done
if [ -e {name} ] || [ -L {name} ]; then rm -rf -- {name}; fi
# Another connection may have put the same build in place meanwhile; it is checked after.
mv -T -- {upload} {name} 2>/dev/null || rm -rf -- {upload}
"""


def build_cleanup_script(keep):
    """Remove every build in ~/.tsunami-ng but keep, older copies named after their hash
    included, and uploads abandoned more than an hour ago."""
    return f"""
cd "$HOME/.tsunami-ng" 2>/dev/null || exit 0
for entry in r[0-9]*-* u-* tsunami-???????????????? tsunamid-????????????????; do
    if [ "$entry" != {keep} ] && {{ [ -e "$entry" ] || [ -L "$entry" ]; }}; then
        rm -rf -- "$entry"
    fi
done
find . -maxdepth 1 -name '.upload-*' -mmin +60 -exec rm -rf -- {{}} + 2>/dev/null
:
"""


@contextmanager
def cleaned(folder):
    """Remove folder and its contents afterwards."""
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def read_output(stream):
    """The last 16 KiB of a command's output, without progress lines."""
    stream.seek(0)
    return os.fsdecode(without_progress(stream.read())[-16384:]).strip()


# For uploads: the receiver on the server sends UDP out to the machine that SSH came from,
# which opens the server's own firewall to the data coming back from there. Over IPv6 that
# address is of no use, as the data travels over IPv4.
PUNCH_BACK = """
punch=${SSH_CONNECTION:-}
punch=${punch%% *}
case "$punch" in *[!0-9.]*) punch= ;; esac
"""

# Machine types the macOS app carries Linux programs for, as uname -m names them.
HELPER_MACHINES = ("x86_64", "aarch64")

# How long a command through the SSH connection may take to show that the connection still
# works, after something failed.
PROBE_TIMEOUT = 10
# Seconds to wait before each attempt to log in again once the connection is found gone: the
# network it went with (a VPN turned off, Wi-Fi changed) may take a moment to settle.
RELOGIN_DELAYS = (0, 2, 5, 10, 20)
# Failures that logging in again a moment later would not mend.
LOGIN_REFUSALS = ("permission denied", "host key verification failed", "login cancelled",
                  "remote host identification has changed")


class Reconnected(RuntimeError):
    """An action failed because the SSH connection was lost; a new login has replaced it, so
    the action may be run again."""


class RemoteSession:
    def __init__(self, target, port, server_binary, client_binary, *, ssh_port=None):
        self.target = target
        self.port = port
        self.ssh_port = ssh_port
        self.ssh_options = ["-o", f"Port={ssh_port}"] if ssh_port is not None else []
        self.server_binary = server_binary
        self.client_binary = client_binary
        self.temp = tempfile.TemporaryDirectory(prefix="tsunami-ssh-", dir=TEMP_ROOT)
        self.control = str(Path(self.temp.name) / "control")
        self.build = None       # the folder in ~/.tsunami-ng of the programs to run, once known
        self.tools = None       # compression tools the server has, once asked
        self.tar = None         # whether the server has tar for small-file streams, once asked
        self.machine = None     # the server's machine type, once asked (see helper)
        self.sftp = SftpSession(lambda: self.ssh("sftp", subsystem=True))     # for listings and changes
        self.askpass = None     # the program that asked for the login's password, if any
        self.logins = 0         # successful logins, so a failure can tell it came before a new one
        self.lost = False       # the connection went and logging in again has failed so far
        self.relogin = Lock()   # one new login at a time, whichever thread found the connection gone

    def master_command(self, batch=False):
        return [*SSH, *self.ssh_options, "-M", "-N", "-f", "-S", self.control, "-o", "ControlPersist=no",
                "-o", "ClearAllForwardings=yes", "-o", "ServerAliveInterval=15",
                "-o", "ServerAliveCountMax=3", "-o", "ConnectTimeout=10",
                *(["-o", "BatchMode=yes"] if batch else []), "--", self.target]

    def authenticate(self, cancel=None, askpass=None):
        self.askpass = askpass
        if not askpass:
            subprocess.run(self.master_command(), check=True)
        else:
            self.start_master(cancel, self.askpass_environment())
        self.logins += 1

    def askpass_environment(self):
        return {**os.environ, "SSH_ASKPASS": str(self.askpass), "SSH_ASKPASS_REQUIRE": "force",
                "TSUNAMI_NG_ASKPASS": "1"}

    def start_master(self, cancel, env=None, batch=False):
        """Log in in the background, with nothing asked on the terminal."""
        with capture() as errors, subprocess.Popen(
            self.master_command(batch), env=env, **new_group(), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=errors,
        ) as process:
            while process.poll() is None:
                if cancel.wait(0.1):
                    stop_group(process)
                    raise RuntimeError("SSH login cancelled")
            if process.returncode:
                raise RuntimeError(read_output(errors) or f"SSH exited with status {process.returncode}")

    def responsive(self):
        """Whether the SSH connection still runs commands. A connection whose network went
        away (a VPN turned off, say) can take a while to fail by itself; this waits at most
        PROBE_TIMEOUT seconds for an answer."""
        try:
            run_client(self.ssh("true"), Event(), timeout=PROBE_TIMEOUT)
            return True
        except (OSError, RuntimeError):
            return False

    def recover(self, cancel, logins):
        """After an action begun with self.logins at logins failed: whether the SSH connection
        has been replaced since, by another thread or here, because it had stopped working.
        False if it still works, so the failure was the action's own. Raises if the connection
        is gone and logging in again fails."""
        with self.relogin:
            if self.logins != logins:
                return True
            if cancel.is_set() or self.responsive():
                return False
            self.reconnect(cancel)
            return True

    def reconnect(self, cancel):
        """Replace a connection that stopped working with a new login. While the network may
        still be settling, try a few times; once that has failed, only once each time asked."""
        tsunami_debug.log.info("SSH connection to %s stopped answering; logging in again", self.target)
        self.sftp.close()
        try:
            run_client([*SSH, *self.ssh_options, "-S", self.control, "-O", "exit", "--", self.target],
                       Event(), timeout=5)
        except (OSError, RuntimeError):
            pass
        try:
            Path(self.control).unlink()     # left by a master that did not exit: make room
        except OSError:
            pass
        delays = RELOGIN_DELAYS[:1] if self.lost else RELOGIN_DELAYS
        for attempt, delay in enumerate(delays):
            if cancel.wait(delay):
                raise RuntimeError("Cancelled")
            try:
                if self.askpass:
                    self.start_master(cancel, self.askpass_environment())
                else:   # the terminal is the interface's now: only keys and agents can log in
                    self.start_master(cancel, batch=True)
                break
            except RuntimeError as error:
                refused = any(text in str(error).lower() for text in LOGIN_REFUSALS)
                if cancel.is_set() or refused or attempt == len(delays) - 1:
                    self.lost = True
                    raise RuntimeError(f"The SSH connection was lost and logging in again failed: {error}") \
                        from error
        self.lost = False
        self.logins += 1
        tsunami_debug.log.info("Logged in to %s again", self.target)

    def guarded(self, cancel, action, *arguments):
        """Run action(*arguments); if it fails because the SSH connection stopped working and a
        new login replaced it, raise Reconnected, so that it can be run again."""
        logins = self.logins
        try:
            return action(*arguments)
        except (OSError, RuntimeError, ValueError) as error:
            if isinstance(error, Reconnected) or cancel.is_set() or not self.recover(cancel, logins):
                raise
            raise Reconnected(str(error)) from error

    def ssh(self, *arguments, subsystem=False):
        """The ssh command running arguments (a shell script) on the server, or with subsystem,
        that subsystem (sftp)."""
        options = ["-s"] if subsystem else []
        if not subsystem and arguments:
            arguments = (posix_shell(" ".join(arguments)),)
        return [*SSH, *self.ssh_options, "-T", "-S", self.control, "-o", "BatchMode=yes",
                "-o", "ProxyCommand=false", *options, "--", self.target, *arguments]

    def connect(self, directory, cancel):
        resolved, _ = run_client([*SSH, *self.ssh_options, "-G", "--", self.target], cancel, timeout=10)
        self.host = next((line.split(" ", 1)[1] for line in os.fsdecode(resolved).splitlines()
                          if line.startswith("hostname ")), self.target.rsplit("@", 1)[-1])
        return self.list(directory, cancel)

    def listing(self, directory, cancel, change=None):
        """List directory, after making change if given. A listing that failed because the
        connection was lost is tried once more over a new one; a change is not, as it may have
        been made before the connection went."""
        try:
            return self.guarded(cancel, list_directory, None, directory, cancel, change, self.sftp)
        except Reconnected as error:
            if change is not None:
                raise RuntimeError(f"{error} (the SSH connection was lost and has been opened again; "
                                   "check whether the change was made)") from error
        return list_directory(None, directory, cancel, session=self.sftp)

    def list(self, directory, cancel):
        return self.listing(directory, cancel)

    def walk(self, path, cancel):
        return walk_directory(self.ssh("sftp", subsystem=True), path, cancel)

    def make_directories(self, path, cancel):
        """Create a remote directory and any missing parents."""
        run_client(self.ssh(f"mkdir -p -- {shlex.quote(str(path))}"), cancel, timeout=30)
        return ""

    def make_directory(self, path, directory, cancel):
        return self.listing(directory, cancel,
                              lambda sftp: sftp.mkdir(path))

    def delete(self, items, directory, cancel):
        """Delete (path, is_directory) pairs, then list directory."""
        def change(sftp):
            for path, is_directory in items:
                try:
                    sftp.delete(path, is_directory)
                except RuntimeError as error:
                    if cancel.is_set():
                        raise
                    raise RuntimeError(f"{path}: {error}") from error
        return self.listing(directory, cancel, change)

    def rename(self, source, target, directory, cancel):
        return self.listing(directory, cancel,
                              lambda sftp: sftp.rename(source, target))

    # Prints one SHA-256 per path, in order, or "-" for a file that could not be read.
    # GNU tools prefix the line with a backslash when the name holds one, hence the strip.
    CHECKSUM_SCRIPT = r"""
        if command -v sha256sum >/dev/null 2>&1; then sum256() { sha256sum -b -- "$1"; }
        elif command -v shasum >/dev/null 2>&1; then sum256() { shasum -a 256 -b -- "$1"; }
        elif command -v openssl >/dev/null 2>&1; then sum256() { openssl dgst -sha256 -r "$1"; }
        else echo "The server has no sha256sum, shasum or openssl to check files with" >&2; exit 3
        fi
        for path in %s; do
            if digest=$(sum256 "$path" </dev/null 2>/dev/null); then
                digest=${digest#\\}
                printf 'TSUNAMI-NG-ANSWER %%.64s\n' "$digest"
            else
                echo 'TSUNAMI-NG-ANSWER -'
            fi
        done
    """

    def checksums(self, paths, cancel):
        """SHA-256 hex digests of remote files, with None for any that could not be read."""
        safe = [path if path.startswith("/") else "./" + path for path in map(str, paths)]
        script = self.CHECKSUM_SCRIPT % " ".join(shlex.quote(path) for path in safe)
        output, _ = run_client(self.ssh(script), cancel)
        digests = [line.strip() for line in answers(output)]
        if len(digests) != len(safe):
            other = unexpected(output)
            raise RuntimeError(f"The server answered with {len(digests)} checksums for {len(safe)} files"
                               + (f"; it also printed: {other}" if other else ""))
        return [None if digest == "-" else digest.lower() for digest in digests]

    SAMPLE_SCRIPT = r"""
        if command -v sha256sum >/dev/null 2>&1; then sumin() { sha256sum -b; }
        elif command -v shasum >/dev/null 2>&1; then sumin() { shasum -a 256 -b; }
        elif command -v openssl >/dev/null 2>&1; then sumin() { openssl dgst -sha256 -r; }
        else exit 3
        fi
        path=%s
        [ -f "$path" ] || exit 4
        for block in %s; do
            digest=$(dd if="$path" bs=65536 skip="$block" count=%d 2>/dev/null | sumin) || exit 5
            printf '%%.64s\n' "$digest"
        done
    """

    def samples(self, path, offsets, length, cancel):
        """SHA-256 of length bytes at each offset (multiples of 64 KiB) of a remote file, or
        None if they cannot be read."""
        script = self.SAMPLE_SCRIPT % (shlex.quote(str(path)), " ".join(str(offset // 65536) for offset in offsets),
                                       length // 65536)
        try:
            output, _ = run_client(self.ssh(script), cancel, timeout=60)
        except RuntimeError:
            if cancel.is_set():
                raise
            return None
        digests = os.fsdecode(output).split()
        return digests if len(digests) == len(offsets) else None

    def helper(self, binary, cancel):
        """The program to upload for binary. The macOS app has no Linux programs of its own to
        send, so it carries one build per machine type, in folders beside where binary would
        be, named as uname -m names them (x86_64, aarch64); binary itself is not there. Linux
        installs, which have no such folders, upload binary itself."""
        if binary.is_file() or not any((binary.parent / machine).is_dir() for machine in HELPER_MACHINES):
            return binary
        if self.machine is None:
            output, _ = run_client(self.ssh("uname -m"), cancel, timeout=15)
            self.machine = os.fsdecode(output).strip()
        build = binary.parent / self.machine / binary.name
        if not build.is_file():
            raise FileNotFoundError(f"This app has no {binary.name} for {self.machine or 'unknown'} servers; "
                                    f"it has builds for {', '.join(HELPER_MACHINES)}")
        return build

    def release(self, cancel):
        """Our own build of the programs to upload, checked (see tsunami_release)."""
        client = self.helper(self.client_binary, cancel)
        server = self.helper(self.server_binary, cancel)
        if client.name != "tsunami" or server.name != "tsunamid" or client.parent != server.parent:
            raise ReleaseError(f"tsunami and tsunamid must be in one folder, with their signed MANIFEST "
                               f"(given {client} and {server})")
        return load_release(client.parent)

    def programs(self, cancel):
        """The folder in ~/.tsunami-ng on the server with the tsunami and tsunamid to run."""
        if self.build:
            return self.build
        key = (self.target, self.ssh_port)
        known = CHECKED.get(key)
        if known:
            output, _ = run_client(self.ssh(build_present_script(known)), cancel, timeout=15)
            if answers(output) == ["yes"]:
                self.build = known
                return known
        output, _ = run_client(self.ssh(LIST_BUILDS), cancel, timeout=15)
        names = []
        for line in answers(output):
            kind, _, value = line.partition(" ")
            if kind == "machine":
                self.machine = value
            elif kind == "build":
                names.append(value)
        release = self.release(cancel)
        chosen = None
        for name in candidates(release, names):
            hashes = self.build_hashes(name, cancel)
            if name == release.name:
                chosen = name if hashes == release.hashes else None
                break
            try:
                check_newer(name, self.read_build_file(name, MANIFEST, cancel),
                            self.read_build_file(name, SIGNATURE, cancel), self.machine, hashes or {})
            except RuntimeError:
                if cancel.is_set():
                    raise
                continue        # damaged or not ours: the next one, or our own
            chosen = name
            break
        if chosen is None:
            self.install(release, cancel)
            if self.build_hashes(release.name, cancel) != release.hashes:
                raise RuntimeError("The Tsunami programs uploaded to the server are not the ones sent")
            chosen = release.name
        if release.signed:
            try:
                run_client(self.ssh(build_cleanup_script(chosen)), cancel, timeout=30)
            except RuntimeError:
                if cancel.is_set():
                    raise
        CHECKED[key] = self.build = chosen
        return chosen

    def build_hashes(self, name, cancel):
        """{program: SHA-256} of a build on the server, or None if it is not all there."""
        output, _ = run_client(self.ssh(build_check_script(name)), cancel, timeout=60)
        hashes = dict(line.split(" ", 1) for line in answers(output) if " " in line)
        return hashes if set(hashes) == set(PROGRAMS) else None

    def read_build_file(self, name, file, cancel):
        output, _ = run_client(self.ssh(f'cat -- "$HOME/.tsunami-ng/{name}/{file}"'), cancel, timeout=15)
        return output

    def install(self, release, cancel):
        """Upload our build to the server, as ~/.tsunami-ng/<release.name>."""
        upload = ".tsunami-ng/.upload-" + secrets.token_hex(12)
        batch = f"mkdir {upload}\n" + "".join(f'put "./{local.name}" "{upload}/{name}"\n'
                                              for local, name in release.files())
        try:
            run_client(
                [*SFTP, *self.ssh_options, "-b", "-", "-o", f"ControlPath={self.control}", "-o", "BatchMode=yes",
                 "-o", "ProxyCommand=false", "--", self.target],
                cancel, input_data=batch.encode(), cwd=release.folder, timeout=120,
            )
            run_client(self.ssh(build_install_script(upload.split("/", 1)[1], release.name)), cancel, timeout=15)
        finally:
            run_client(self.ssh(f'cd "$HOME" && rm -rf -- {upload}'), Event(), timeout=5)

    @contextmanager
    def remote_process(self, script, secret, errors, direction):
        # Keep stdout on the SSH channel for readiness checks and local diagnostics.
        # The FIFO lets the transfer shell keep its existing exit status and traps.
        logging = f"""
            set -eu
            IFS= read -r TSUNAMI_NG_PASSPHRASE
            export TSUNAMI_NG_PASSPHRASE
            transfer_umask=$(umask)
            umask 077
            log_dir="$HOME/.tsunami-ng/logs"
            if [ -L "$log_dir" ]; then
                echo "Remote Tsunami log directory is a symbolic link" >&2
                exit 1
            fi
            mkdir -p -- "$log_dir"
            log=$(mktemp -- "$log_dir/{direction}.XXXXXXXXXX")
            pipe_dir=$(mktemp -d)
            pipe="$pipe_dir/output"
            trap 'rm -f -- "$pipe"; rmdir -- "$pipe_dir"' EXIT
            mkfifo -- "$pipe"
            tee -a -- "$log" <"$pipe" &
            exec >"$pipe" 2>&1
            rm -- "$pipe"
            rmdir -- "$pipe_dir"
            trap - EXIT
            umask "$transfer_umask"
            printf '%s Remote Tsunami log: %s\\n' "$(date '+%Y-%m-%d %H:%M:%S %z')" "$log"
        """
        process = subprocess.Popen(self.ssh(logging + script), stdin=subprocess.PIPE, stdout=errors,
                                   stderr=subprocess.STDOUT)
        failed = False
        try:
            process.stdin.write(secret.encode("ascii") + b"\n")
            process.stdin.flush()
            yield process
        except BaseException:
            failed = True
            raise
        finally:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                if not failed:      # otherwise what went wrong is the error to tell
                    raise RuntimeError("SSH did not acknowledge remote shutdown") from None

    @contextmanager
    def forward_download(self, cancel, remote_port):
        args = [*SSH, *self.ssh_options, "-S", self.control, "-O"]
        target = ["--", self.target]
        if cancel.is_set():
            raise RuntimeError("Cancelled")
        # Ask the OS for a free loopback port. OpenSSH only supports automatic
        # allocation for remote forwards, so retry if another process claims it
        # before the SSH master binds.
        for attempt in range(3):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            route = f"127.0.0.1:{port}:127.0.0.1:{remote_port}"
            try:
                run_client([*args, "forward", "-L", route, *target], Event(), timeout=10)
                break
            except RuntimeError as error:
                if "address already in use" not in str(error).lower() or attempt == 2:
                    raise RuntimeError(f"Could not open SSH download forwarding: {error}") from error
        try:
            if cancel.is_set():
                raise RuntimeError("Cancelled")
            yield port
        finally:
            run_client([*args, "cancel", "-L", route, *target], Event(), timeout=5)

    @contextmanager
    def sender(self, sources, cancel, probe):
        """Serve remote files to one client session; yields (address, port, secret, work).
        Sources are absolute paths, which the client then requests by the same names. work is
        a private folder on the server whose files may be requested too, such as compressed
        copies, or None if it could not be made."""
        for source in sources:
            if not source.is_absolute() or "\n" in str(source) or "\r" in str(source):
                raise ValueError(f"Cannot serve {source} over Tsunami")
        files = " ".join(shlex.quote(str(source)) for source in sources)
        daemon = f"{self.programs(cancel)}/tsunamid"
        secret = secrets.token_hex(32)
        script = f"""
            receiver=${{SSH_CONNECTION%% *}}
            case "$receiver" in
                ""|*[!0-9.]*)
                    echo "SSH must arrive from an IPv4 address for Tsunami UDP downloads" >&2
                    exit 1 ;;
            esac
            printf 'Sending UDP to %s\\n' "$receiver"
            # Compressed copies are made in here during the session, and served from it.
            work=$(mktemp -d -- "$HOME/.tsunami-ng/work.XXXXXXXXXX" 2>/dev/null) || work=
            [ -z "$work" ] || printf '{WORK_MARKER.decode()}%s\\n' "$work"
            cd /
            exec 3<&0
            # --punch lets a client behind NAT open the UDP path; without a punch the
            # server falls back to sending to the SSH client address. Its TCP port is on
            # loopback and reached through SSH, so any free one does, and other sessions
            # to this server (another window, another user) each get their own.
            setsid "$HOME/.tsunami-ng/{daemon}" --managed --punch --port=0 \
                --upload-receiver="$receiver" ${{work:+"--managed-dir=$work"}} {files} </dev/null &
            server=$!
            stop() {{
                trap - EXIT HUP INT TERM
                [ -z "$work" ] || rm -rf -- "$work"
                kill -TERM "-$server" 2>/dev/null || kill -TERM "$server" 2>/dev/null || :
                wait "$server" 2>/dev/null || :
            }}
            trap stop EXIT
            trap 'exit 1' HUP INT TERM
            cat <&3 >/dev/null
        """
        with capture() as output:
            try:
                with self.remote_process(script, secret, output, "download") as process:
                    deadline = time.monotonic() + 8
                    remote_port = None
                    while process.poll() is None and not cancel.is_set():
                        # The server prints the port it listens on as a line of its own.
                        remote_port = next((int(line) for line in pread(output, 16384, 0).splitlines()
                                            if line.strip().isdigit()), None)
                        if remote_port is not None:
                            break
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Remote Tsunami sender did not open its TCP listener")
                        cancel.wait(0.1)
                    else:
                        raise RuntimeError("Cancelled" if cancel.is_set() else "Remote sender exited")
                    with self.forward_download(cancel, remote_port) as forwarded_port:
                        try:
                            probe("127.0.0.1", forwarded_port, secret)
                        except (OSError, RuntimeError, ValueError) as error:
                            raise RuntimeError(
                                f"Could not reach remote Tsunami through SSH forwarding: {error}"
                            ) from error
                        found = [line[len(WORK_MARKER):] for line in
                                 pread(output, 16384, 0).splitlines() if line.startswith(WORK_MARKER)]
                        work = os.fsdecode(found[0]) if found and found[0].startswith(b"/") else None
                        yield "127.0.0.1", forwarded_port, secret, work
            except (OSError, RuntimeError) as error:
                diagnostics = read_output(output)
                if diagnostics and not cancel.is_set():
                    raise RuntimeError(f"{error}\n{diagnostics}") from error
                raise

    def upload(self, source, destination, size, local_server, cancel, progress=None):
        request = transfer_name(source.name)
        transfer_name(destination.name)
        if source.stat().st_size != size:
            raise OSError("Local file size changed after it was queued")
        self.receiver = f"{self.programs(cancel)}/tsunami"
        receiver = socket.gethostbyname(self.host)
        secret = secrets.token_hex(32)
        command = [local_server, "--managed", "--punch-first", "--port=0", f"--upload-receiver={receiver}", request]
        env = {**os.environ, "TSUNAMI_NG_PASSPHRASE": secret}
        udp_target = f"Sending UDP to {receiver}"
        with capture() as errors:
            sender = subprocess.Popen(command, cwd=source.parent, env=env, **new_group(),
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
            try:
                try:
                    if not wait_readable([sender.stdout], 5):
                        raise RuntimeError("Local Tsunami sender did not report its port")
                    port = sender.stdout.readline().strip()
                    if not port.isdigit():
                        raise RuntimeError("Local Tsunami sender failed to start")
                    details = self.forward_upload(int(port), request, destination, size, secret, cancel,
                                                  progress)
                finally:
                    stop_group(sender)
                    sender.wait()
                    sender.stdout.close()
            except (OSError, RuntimeError) as error:
                if not cancel.is_set():
                    diagnostics = read_output(errors)
                    raise RuntimeError("\n".join(filter(None, (str(error), udp_target, diagnostics)))) from error
                raise
            diagnostics = read_output(errors)
            return "\n".join(filter(None, (udp_target, details, diagnostics)))

    def forward_upload(self, local_port, request, destination, size, secret, cancel, progress=None):
        with self.forward_remote(local_port, cancel) as port:
            return self.receive_upload(port, request, destination, size, secret, cancel, progress)

    @contextmanager
    def forward_remote(self, local_port, cancel):
        """Forward a server loopback port to local_port; yields the server's port."""
        args = [*SSH, *self.ssh_options, "-S", self.control, "-O"]
        target = ["--", self.target]
        route = f"127.0.0.1:{{}}:127.0.0.1:{local_port}"
        # Finish the forwarding request even if cancelled, so its port is known
        # and can always be removed from the SSH master.
        output, _ = run_client([*args, "forward", "-R", route.format(0), *target],
                               Event(), timeout=10)
        if not output.strip().isdigit():
            raise RuntimeError("SSH did not report an upload forwarding port")
        port = int(output.strip())
        try:
            if cancel.is_set():
                raise RuntimeError("Cancelled")
            yield port
        finally:
            run_client([*args, "cancel", "-R", route.format(port), *target], Event(), timeout=5)

    def can_stream(self, cancel):
        """Whether the server has tar, for sending small files many to a stream; asked once per session."""
        if self.tar is None:
            output, _ = run_client(self.ssh(CHECK_TAR), cancel, timeout=15)
            self.tar = b"yes" in output
        return self.tar

    def compression_tools(self, cancel):
        """The compression tools the server has, asked once per session."""
        if self.tools is None:
            output, _ = run_client(self.ssh(REMOTE_TOOLS), cancel, timeout=15)
            self.tools = frozenset(os.fsdecode(output).split())
        return self.tools

    def compress_remote(self, tool, source, work, cancel, report=None):
        """Compress a server file into work; returns (path, size), or raises Skipped when it is
        not worth it. report is called with the bytes read so far."""
        result = None
        with subprocess.Popen(self.ssh(remote_compress_script(tool, source, work)), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            buffer = b""
            try:
                while True:
                    if cancel.is_set():
                        raise RuntimeError("Cancelled")
                    if not wait_readable([process.stdout], 0.2):
                        continue
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    buffer += chunk
                    *lines, buffer = buffer.split(b"\n")
                    for line in lines:
                        word, _, rest = os.fsdecode(line).partition(" ")
                        if word == "PROGRESS" and rest.isdigit() and report is not None:
                            report(int(rest))
                        elif word in ("COMPRESSED", "SKIPPED"):
                            result = word, rest
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
        if result is None:
            raise Skipped("compression on the server stopped unexpectedly")
        if result[0] == "SKIPPED":
            raise Skipped(result[1])
        size, _, path = result[1].partition(" ")
        return path, int(size)

    # Deletes the files named first, printing the number of each one still there, then
    # removes the folders named after them that are empty; folders with anything left stay.
    REMOVE_SCRIPT = r"""
        index=0
        for path in %s; do
            rm -f -- "$path" 2>/dev/null
            if [ -e "$path" ] || [ -L "$path" ]; then echo "$index"; fi
            index=$((index + 1))
        done
        for folder in %s; do rmdir -- "$folder" 2>/dev/null; done
        exit 0
    """

    def remove_moved(self, files, folders, cancel):
        """Delete the originals of moved files, then the folders they leave empty (deepest
        first); returns the files that could not be deleted."""
        def quoted(paths):
            safe = [path if path.startswith("/") else "./" + path for path in map(str, paths)]
            return " ".join(shlex.quote(path) for path in safe) or "''"
        script = self.REMOVE_SCRIPT % (quoted(files) if files else "", quoted(folders) if folders else "")
        output, _ = run_client(self.ssh(script), cancel, timeout=120)
        kept = {int(line) for line in os.fsdecode(output).split() if line.isdigit()}
        return [path for index, path in enumerate(files) if index in kept]

    def remove_quietly(self, path):
        """Remove a leftover file on the server, if the session still works."""
        try:
            run_client(self.ssh(f"rm -f -- {shlex.quote(str(path))}"), Event(), timeout=5)
        except (OSError, RuntimeError):
            pass

    def install_compressed(self, tool, packed, destination, size, cancel):
        """Decompress an uploaded copy into place on the server."""
        run_client(self.ssh(remote_install_script(tool, packed, destination, size)), cancel)

    def stop_receiver(self, output):
        """Stop a batch receiver mid-file; it removes its partial file as it exits."""
        found = [line[len(RECEIVER_MARKER):] for line in pread(output, 65536, 0).splitlines()
                 if line.startswith(RECEIVER_MARKER)]
        if found and found[0].isdigit():
            try:
                run_client(self.ssh(f"kill -TERM {int(found[0])} 2>/dev/null || :"), Event(), timeout=5)
            except (OSError, RuntimeError):
                pass    # it also gives up once its connection to the stopped sender fails

    @contextmanager
    def receiver_batch(self, sources, local_server, cancel, max_rate=None):
        """Serve local files to one receiver on the server; yields (process, output, work).

        Write NUL-terminated pairs of local source and remote destination to
        process.stdin; the receiver's batch markers and progress lines arrive in
        output, a file. Sources are absolute paths, which are requested by the same names.
        Files in work, a private local folder, may be requested too, such as compressed copies.
        max_rate, in Mbit/s, caps how fast the local server sends."""
        for source in sources:
            if not source.is_absolute() or "\n" in str(source) or "\r" in str(source):
                raise ValueError(f"Cannot serve {source} over Tsunami")
        self.receiver = f"{self.programs(cancel)}/tsunami"
        receiver = socket.gethostbyname(self.host)
        secret = secrets.token_hex(32)
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "tsunami-ng"
        private_folder(cache)
        work = tempfile.mkdtemp(prefix="work.", dir=cache)
        command = [local_server, "--managed", "--punch-first", "--port=0", f"--upload-receiver={receiver}",
                   f"--managed-dir={work}", *([f"--max-rate={max_rate:g}"] if max_rate else []),
                   *map(str, sources)]
        env = {**os.environ, "TSUNAMI_NG_PASSPHRASE": secret}
        # The receiver keeps this shell's process ID, which Cancel uses to stop it mid-file.
        script = (f'echo "{RECEIVER_MARKER.decode()}$$"\n' + PUNCH_BACK +
                  f'TSUNAMI_NG_PUNCH_HOST="$punch" TSUNAMI_NG_PROGRESS=1 exec "$HOME/.tsunami-ng/{self.receiver}" '
                  f'--receive-batch 127.0.0.1 "$forwarded_port"')
        with capture() as errors, cleaned(work):
            sender = subprocess.Popen(command, cwd="/", env=env, **new_group(),
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)

            def stop_sender():
                # Without its sender the receiver's connection fails, so it gives up promptly.
                stop_group(sender)
                sender.wait()

            try:
                try:
                    if not wait_readable([sender.stdout], 5):
                        raise RuntimeError("Local Tsunami sender did not report its port")
                    port = sender.stdout.readline().strip()
                    if not port.isdigit():
                        raise RuntimeError("Local Tsunami sender failed to start")
                    with self.forward_remote(int(port), cancel) as forwarded, \
                            capture() as output, \
                            self.remote_process(f"forwarded_port={forwarded}\n" + script,
                                                secret, output, "upload") as process:
                        try:
                            yield process, output, Path(work)
                        finally:
                            if cancel.is_set():
                                stop_sender()
                                self.stop_receiver(output)
                finally:
                    stop_sender()
                    sender.stdout.close()
            except (OSError, RuntimeError) as error:
                if not cancel.is_set():
                    diagnostics = read_output(errors)
                    raise RuntimeError("\n".join(filter(None, (str(error), f"Sending UDP to {receiver}",
                                                                 diagnostics)))) from error
                raise

    def receive_upload(self, port, request, destination, size, secret, cancel, progress=None):
        name = shlex.quote("./" + destination.name)
        folder = shlex.quote(str(destination.parent))
        script = PUNCH_BACK + f"""
            mkdir -p -- {folder}
            cd {folder}
            if [ -e {name} ] || [ -L {name} ]; then
                echo "Remote destination already exists" >&2
                exit 1
            fi
            stage=$(mktemp -d -- .tsunami-ng.XXXXXXXXXX)
            receiver=
            watcher=
            stop() {{
                trap - EXIT HUP INT TERM
                if [ -n "$receiver" ]; then
                    kill "$receiver" 2>/dev/null || :
                    wait "$receiver" 2>/dev/null || :
                fi
                if [ -n "$watcher" ]; then
                    kill "$watcher" 2>/dev/null || :
                    wait "$watcher" 2>/dev/null || :
                fi
                rm -rf -- "$stage"
            }}
            trap stop EXIT
            trap 'exit 1' HUP INT TERM
            exec 3<&0
            (IFS= read -r unused <&3 || kill -TERM "$$" 2>/dev/null) &
            watcher=$!
            TSUNAMI_NG_PUNCH_HOST="$punch" TSUNAMI_NG_PROGRESS=1 "$HOME/.tsunami-ng/{self.receiver}" \
                --download-file 127.0.0.1 {port} {shlex.quote(request)} "$stage/download" </dev/null &
            receiver=$!
            wait "$receiver"
            receiver=
            if [ "$(stat -c %s -- "$stage/download")" != {size} ]; then
                echo "Uploaded size differs from the queued file size" >&2
                exit 1
            fi
            ln -T -- "$stage/download" {name}
        """
        with capture() as output:
            with self.remote_process(script, secret, output, "upload") as process:
                offset = 0
                while process.poll() is None:
                    if cancel.wait(0.2):
                        raise RuntimeError("Cancelled")
                    if progress is not None:
                        # The receiver's progress lines arrive in the output file through SSH.
                        data = pread(output, 1 << 20, offset)
                        complete = data.rfind(b"\n") + 1
                        offset += complete
                        for line in data[:complete].split(b"\n"):
                            update = progress_line(line)
                            if update is not None:
                                progress(*update)
                details = read_output(output)
                if process.returncode != 0:
                    raise RuntimeError(details or "Remote Tsunami receiver failed")
                return details

    def close(self):
        self.sftp.close()
        try:
            if Path(self.control).exists():
                run_client([*SSH, *self.ssh_options, "-S", self.control, "-O", "exit", "--", self.target],
                           Event(), timeout=5)
        finally:
            self.temp.cleanup()
