"""Browse and provision a Tsunami peer over a managed OpenSSH connection."""
from contextlib import contextmanager
from functools import cache
import hashlib
import os
from pathlib import Path
import secrets
import select
import selectors
import signal
import socket
import shlex
import subprocess
import tempfile
from threading import Event
import time

from tsunami_sftp import list_directory, walk_directory


PROGRESS_MARKER = b"TSUNAMI-NG-PROGRESS "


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
                          stdin=subprocess.DEVNULL, env=env) as process, \
            selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        selector.register(process.stderr, selectors.EVENT_READ)
        while selector.get_map():
            if cancel.is_set() or (deadline is not None and time.monotonic() >= deadline):
                process.kill()
                process.wait()
                raise RuntimeError("Cancelled" if cancel.is_set() else "Operation timed out")
            for key, _ in selector.select(0.2):
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                elif key.fileobj is process.stdout:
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


@cache
def versioned_name(prefix, binary):
    """Name a remote copy after its contents, so a rebuilt binary is installed anew."""
    digest = hashlib.sha256(Path(binary).read_bytes()).hexdigest()[:16]
    return f"{prefix}-{digest}"


def read_output(stream):
    """The last 16 KiB of a command's output, without progress lines."""
    stream.seek(0)
    return os.fsdecode(without_progress(stream.read())[-16384:]).strip()


class RemoteSession:
    def __init__(self, target, port, server_binary, client_binary, *, ssh_port=None):
        self.target = target
        self.port = port
        self.ssh_options = ["-o", f"Port={ssh_port}"] if ssh_port is not None else []
        self.server_binary = server_binary
        self.client_binary = client_binary
        self.temp = tempfile.TemporaryDirectory(prefix="tsunami-ssh-", dir="/tmp")
        self.control = str(Path(self.temp.name) / "control")
        self.binaries = set()

    def authenticate(self, cancel=None, askpass=None):
        command = ["ssh", *self.ssh_options, "-M", "-N", "-f", "-S", self.control, "-o", "ControlPersist=no",
                   "-o", "ClearAllForwardings=yes", "-o", "ServerAliveInterval=15",
                   "-o", "ServerAliveCountMax=3", "-o", "ConnectTimeout=10", "--", self.target]
        if not askpass:
            subprocess.run(command, check=True)
            return

        env = {**os.environ, "SSH_ASKPASS": str(askpass), "SSH_ASKPASS_REQUIRE": "force",
               "TSUNAMI_NG_ASKPASS": "1"}
        with tempfile.TemporaryFile() as errors, subprocess.Popen(
            command, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=errors,
        ) as process:
            while process.poll() is None:
                if cancel.wait(0.1):
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    raise RuntimeError("SSH login cancelled")
            if process.returncode:
                raise RuntimeError(read_output(errors) or f"SSH exited with status {process.returncode}")

    def ssh(self, *arguments, subsystem=False):
        options = ["-s"] if subsystem else []
        return ["ssh", *self.ssh_options, "-T", "-S", self.control, "-o", "BatchMode=yes",
                "-o", "ProxyCommand=false", *options, "--", self.target, *arguments]

    def connect(self, directory, cancel):
        resolved, _ = run_client(["ssh", *self.ssh_options, "-G", "--", self.target], cancel, timeout=10)
        self.host = next((line.split(" ", 1)[1] for line in os.fsdecode(resolved).splitlines()
                          if line.startswith("hostname ")), self.target.rsplit("@", 1)[-1])
        return self.list(directory, cancel)

    def list(self, directory, cancel):
        return list_directory(self.ssh("sftp", subsystem=True), directory, cancel)

    def walk(self, path, cancel):
        return walk_directory(self.ssh("sftp", subsystem=True), path, cancel)

    def make_directories(self, path, cancel):
        """Create a remote directory and any missing parents."""
        run_client(self.ssh(f"mkdir -p -- {shlex.quote(str(path))}"), cancel, timeout=30)
        return ""

    def make_directory(self, path, directory, cancel):
        return list_directory(self.ssh("sftp", subsystem=True), directory, cancel,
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
        return list_directory(self.ssh("sftp", subsystem=True), directory, cancel, change)

    def rename(self, source, target, directory, cancel):
        return list_directory(self.ssh("sftp", subsystem=True), directory, cancel,
                              lambda sftp: sftp.rename(source, target))

    def provision(self, name, binary, cancel):
        if name in self.binaries:
            return
        check = f"""
            set -eu
            umask 077
            dir="$HOME/.tsunami-ng"
            if [ -L "$dir" ]; then
                echo "Remote ~/.tsunami-ng is a symbolic link" >&2
                exit 1
            fi
            mkdir -p "$dir"
            if [ -f "$dir/{name}" ] && [ -x "$dir/{name}" ]; then
                printf installed
            elif [ -e "$dir/{name}" ] || [ -L "$dir/{name}" ]; then
                echo "Remote ~/.tsunami-ng/{name} exists but is not executable" >&2
                exit 1
            else
                printf missing
            fi
        """
        status, _ = run_client(self.ssh(check), cancel, timeout=15)
        if status == b"missing":
            self.install(name, binary, cancel)
        elif status != b"installed":
            raise RuntimeError(f"Unexpected response while checking for remote {name}")
        self.binaries.add(name)

    def install(self, name, binary, cancel):
        if not binary.is_file():
            raise FileNotFoundError(f"Build or supply a Linux {name} binary (looked for {binary})")
        if "\n" in binary.name or "\r" in binary.name:
            raise ValueError("The local binary path cannot contain a newline")
        basename = binary.name.replace("\\", "\\\\").replace('"', '\\"')
        upload = ".tsunami-ng/.upload-" + secrets.token_hex(12)
        batch = f'put "./{basename}" "{upload}"\n'.encode(errors="surrogateescape")
        try:
            run_client(
                ["sftp", *self.ssh_options, "-b", "-", "-o", f"ControlPath={self.control}", "-o", "BatchMode=yes",
                 "-o", "ProxyCommand=false", "--", self.target],
                cancel, input_data=batch, cwd=binary.parent, timeout=60,
            )
            install = f"""
                set -eu
                cd "$HOME"
                chmod 700 {upload}
                if ! ln -T {upload} .tsunami-ng/{name}; then
                    test -f .tsunami-ng/{name} && test -x .tsunami-ng/{name}
                fi
            """
            run_client(self.ssh(install), cancel, timeout=15)
        finally:
            run_client(self.ssh(f'cd "$HOME" && rm -f {upload}'), Event(), timeout=5)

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
        try:
            process.stdin.write(secret.encode("ascii") + b"\n")
            process.stdin.flush()
            yield process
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
                raise RuntimeError("SSH did not acknowledge remote shutdown") from None

    @contextmanager
    def forward_download(self, cancel):
        args = ["ssh", *self.ssh_options, "-S", self.control, "-O"]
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
            route = f"127.0.0.1:{port}:127.0.0.1:{self.port}"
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
    def sender(self, source, cancel, probe):
        request = transfer_name(source.name)
        # provision() keeps whatever copy is installed, so name each build by its contents.
        daemon = versioned_name("tsunamid", self.server_binary)
        self.provision(daemon, self.server_binary, cancel)
        secret = secrets.token_hex(32)
        script = f"""
            receiver=${{SSH_CONNECTION%% *}}
            case "$receiver" in
                ""|*[!0-9.]*)
                    echo "SSH must arrive from an IPv4 address for Tsunami UDP downloads" >&2
                    exit 1 ;;
            esac
            printf 'Sending UDP to %s\\n' "$receiver"
            cd {shlex.quote(str(source.parent))}
            exec 3<&0
            # --punch lets a client behind NAT open the UDP path; without a punch the
            # server falls back to sending to the SSH client address.
            setsid "$HOME/.tsunami-ng/{daemon}" --managed --punch --port={self.port} \
                --upload-receiver="$receiver" {shlex.quote(request)} </dev/null &
            server=$!
            stop() {{
                trap - EXIT HUP INT TERM
                kill -TERM "-$server" 2>/dev/null || kill -TERM "$server" 2>/dev/null || :
                wait "$server" 2>/dev/null || :
            }}
            trap stop EXIT
            trap 'exit 1' HUP INT TERM
            cat <&3 >/dev/null
        """
        with tempfile.TemporaryFile() as output:
            try:
                with self.remote_process(script, secret, output, "download") as process:
                    deadline = time.monotonic() + 8
                    ready = str(self.port).encode("ascii")
                    while process.poll() is None and not cancel.is_set():
                        if ready in os.pread(output.fileno(), 16384, 0).splitlines():
                            break
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Remote Tsunami sender did not open its TCP listener")
                        cancel.wait(0.1)
                    else:
                        raise RuntimeError("Cancelled" if cancel.is_set() else "Remote sender exited")
                    with self.forward_download(cancel) as forwarded_port:
                        try:
                            probe("127.0.0.1", forwarded_port, secret)
                        except (OSError, RuntimeError, ValueError) as error:
                            raise RuntimeError(
                                f"Could not reach remote Tsunami through SSH forwarding: {error}"
                            ) from error
                        yield "127.0.0.1", forwarded_port, request, secret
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
        # provision() keeps whatever copy is installed, so name each build by its contents.
        self.receiver = versioned_name("tsunami", self.client_binary)
        self.provision(self.receiver, self.client_binary, cancel)
        receiver = socket.gethostbyname(self.host)
        secret = secrets.token_hex(32)
        command = [local_server, "--managed", "--port=0", f"--upload-receiver={receiver}", request]
        env = {**os.environ, "TSUNAMI_NG_PASSPHRASE": secret}
        udp_target = f"Sending UDP to {receiver}"
        with tempfile.TemporaryFile() as errors:
            sender = subprocess.Popen(command, cwd=source.parent, env=env, start_new_session=True,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
            try:
                try:
                    if not select.select([sender.stdout], [], [], 5)[0]:
                        raise RuntimeError("Local Tsunami sender did not report its port")
                    port = sender.stdout.readline().strip()
                    if not port.isdigit():
                        raise RuntimeError("Local Tsunami sender failed to start")
                    details = self.forward_upload(int(port), request, destination, size, secret, cancel,
                                                  progress)
                finally:
                    try:
                        os.killpg(sender.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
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
        args = ["ssh", *self.ssh_options, "-S", self.control, "-O"]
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
            return self.receive_upload(port, request, destination, size, secret, cancel, progress)
        finally:
            run_client([*args, "cancel", "-R", route.format(port), *target], Event(), timeout=5)

    def receive_upload(self, port, request, destination, size, secret, cancel, progress=None):
        name = shlex.quote("./" + destination.name)
        folder = shlex.quote(str(destination.parent))
        script = f"""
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
            TSUNAMI_NG_PROGRESS=1 "$HOME/.tsunami-ng/{self.receiver}" \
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
        with tempfile.TemporaryFile() as output:
            with self.remote_process(script, secret, output, "upload") as process:
                offset = 0
                while process.poll() is None:
                    if cancel.wait(0.2):
                        raise RuntimeError("Cancelled")
                    if progress is not None:
                        # The receiver's progress lines arrive in the output file through SSH.
                        data = os.pread(output.fileno(), 1 << 20, offset)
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
        try:
            if Path(self.control).exists():
                run_client(["ssh", *self.ssh_options, "-S", self.control, "-O", "exit", "--", self.target],
                           Event(), timeout=5)
        finally:
            self.temp.cleanup()
