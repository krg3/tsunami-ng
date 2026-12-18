"""An OpenSSH stand-in for Windows, whose own OpenSSH cannot share one login between commands
(it has no ControlMaster). It understands the ssh and sftp command lines tsunami_ssh uses, and
keeps the login in a master process of its own, through Paramiko:

    ssh [-o Option=value]... -M -N -f -S CONTROL -- TARGET       log in; the master stays
    ssh ... -S CONTROL [-T] [-s] -- TARGET COMMAND...             run a command (or subsystem)
    ssh ... -S CONTROL -O forward|cancel -L|-R ROUTE -- TARGET     port forwarding
    ssh ... -S CONTROL -O check|exit -- TARGET
    ssh ... -G -- TARGET                                           hostname, user and port
    sftp ... -b - -o ControlPath=CONTROL -- TARGET                 mkdir and put, from stdin

CONTROL is a file with the master's loopback port and a secret, which every command must
present. Passwords, key passphrases and unknown host keys are asked through SSH_ASKPASS, as
OpenSSH does, unless BatchMode=yes. Host keys are checked against ~/.ssh/known_hosts, and a
host key accepted for the first time is added there. Logins use the SSH agent (Windows' own
OpenSSH agent or Pageant), the keys in ~/.ssh or named by IdentityFile in ~/.ssh/config, then
keyboard-interactive and password logins.

Run as: python tsunami_sshmux.py ssh|sftp ARGUMENTS (command() gives the start of it)."""
import base64
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import shlex
import socket
import struct
import subprocess
import sys
import threading
import time

import tsunami_debug
from tsunami_debug import log, shorten

WINDOWS = os.name == "nt"
MASTER_FLAG = "--master-process"
FROZEN_FLAG = "--tsunami-ng-ssh"        # how a packaged app (PyInstaller) is told to be this

# Frames after a command's request: kind (1 byte), length (4 bytes), data.
STDIN, STDIN_EOF, STDOUT, STDERR, EXIT = range(5)
WINDOW = 16 * 1024 * 1024


def command(tool):
    """The command line that runs this as tool ("ssh" or "sftp")."""
    if getattr(sys, "frozen", False):
        return [sys.executable, FROZEN_FLAG, tool]
    return [sys.executable, str(Path(__file__).resolve()), tool]


class Failure(Exception):
    """Ends the command with a message, as ssh does with status 255."""


# -- Command lines

def parse(argv):
    """(flags, values, options, rest) of an ssh or sftp command line."""
    flags, values, options = set(), {}, {}
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            index += 1
            break
        if argument in ("-o", "-S", "-O", "-L", "-R", "-b", "-p", "-l", "-i", "-F"):
            if index + 1 >= len(argv):
                raise Failure(f"option requires an argument -- {argument[1:]}")
            value = argv[index + 1]
            if argument == "-o":
                key, _, setting = value.partition("=")
                options[key.strip().lower()] = setting.strip()
            else:
                values[argument[1]] = value
            index += 2
            continue
        if argument.startswith("-") and len(argument) > 1:
            flags.update(argument[1:])
            index += 1
            continue
        break
    return flags, values, options, argv[index:]


def local_user():
    """The user name to log in as when none is given: this computer's, in lower case on
    Windows as OpenSSH's ssh there has it (Windows names are "Kyle" where the server's
    account is kyle, and the server tells them apart)."""
    name = getpass.getuser()
    return name.lower() if WINDOWS else name


def resolve(target, values, options):
    """(hostname, user, port, identity files) for a target, as ~/.ssh/config has them."""
    import paramiko
    user, _, host = target.rpartition("@")
    config_path = Path(values.get("F") or Path.home() / ".ssh" / "config")
    entry = {}
    if config_path.is_file():
        try:
            entry = paramiko.SSHConfig.from_path(str(config_path)).lookup(host)
        except Exception:   # an unreadable or unusual config: as if there were none
            entry = {}
    hostname = entry.get("hostname", host)
    user = user or values.get("l") or entry.get("user") or local_user()
    port = int(values.get("p") or options.get("port") or entry.get("port") or 22)
    identities = [os.path.expanduser(path) for path in entry.get("identityfile", [])]
    if "i" in values:
        identities.insert(0, os.path.expanduser(values["i"]))
    return hostname, user, port, identities


# -- Asking the person

def ask(prompt, confirm=False):
    """Ask through SSH_ASKPASS: the answer, True/False to confirm, or None if cancelled."""
    askpass = os.environ.get("SSH_ASKPASS")
    if not askpass:
        return None
    run = [askpass, prompt]
    if not getattr(sys, "frozen", False) and Path(askpass).suffix.lower() not in (".exe", ".bat", ".cmd"):
        run = [sys.executable, askpass, prompt]     # a Python script, which Windows cannot run itself
    env = dict(os.environ)
    if confirm:
        env["SSH_ASKPASS_PROMPT"] = "confirm"
    else:
        env.pop("SSH_ASKPASS_PROMPT", None)
    try:
        result = subprocess.run(run, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=600)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return False if confirm else None
    answer = result.stdout.decode("utf-8", "replace").rstrip("\r\n")
    return answer.strip().lower() == "yes" if confirm else answer


# -- Logging in (the master)

def known_hosts_files():
    files = [Path.home() / ".ssh" / "known_hosts"]
    if WINDOWS:
        files.append(Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "ssh" / "ssh_known_hosts")
    else:
        files.append(Path("/etc/ssh/ssh_known_hosts"))
    return files


def check_host_key(transport, hostname, port, batch):
    import paramiko
    key = transport.get_remote_server_key()
    name = hostname if port == 22 else f"[{hostname}]:{port}"
    known = paramiko.HostKeys()
    for path in known_hosts_files():
        if path.is_file():
            try:
                known.load(str(path))
            except (OSError, paramiko.SSHException):
                pass
    entry = known.lookup(name)
    if entry is not None and key.get_name() in entry:
        if entry[key.get_name()] == key:
            return
        raise Failure(f"The host key of {name} has changed, so someone may be intercepting the "
                      f"connection. If the change is expected, remove its old key from "
                      f"{known_hosts_files()[0]}. Host key verification failed.")
    if batch:
        raise Failure(f"No {key.get_name()} host key is known for {name}. Host key verification failed.")
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")
    if not ask(f"The authenticity of host '{name}' can't be established.\n"
               f"{key.get_name()} key fingerprint is {fingerprint}.\n"
               f"Are you sure you want to continue connecting?", confirm=True):
        raise Failure("Host key verification failed.")
    path = known_hosts_files()[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="ascii") as stream:
        stream.write(f"{name} {key.get_name()} {key.get_base64()}\n")


def load_key(path, batch):
    """A private key from a file, asking for its passphrase if it has one; None if unusable."""
    import paramiko
    try:
        return paramiko.PKey.from_path(path)
    except paramiko.PasswordRequiredException:
        if batch:
            return None
        passphrase = ask(f"Enter passphrase for key '{path}': ")
        if passphrase is None:
            return None
        try:
            return paramiko.PKey.from_path(path, passphrase=passphrase)
        except (paramiko.SSHException, OSError, ValueError):
            return None
    except (paramiko.SSHException, OSError, ValueError):
        return None


def authenticate(transport, hostname, user, identities, batch):
    import paramiko
    log.info("Logging in to %s as %s", hostname, user)
    try:
        transport.auth_none(user)
        return
    except paramiko.BadAuthenticationType as error:
        allowed = list(error.allowed_types)
    except paramiko.AuthenticationException:
        allowed = ["publickey", "keyboard-interactive", "password"]
    log.info("The server accepts %s", ", ".join(allowed))

    def try_key(key, source):
        try:
            transport.auth_publickey(user, key)
        except (paramiko.AuthenticationException, paramiko.SSHException) as error:
            log.info("%s key %s from %s refused: %s", key.get_name(), key.fingerprint, source,
                     error or type(error).__name__)
        return transport.is_authenticated()

    if "publickey" in allowed:
        try:
            agent_keys = paramiko.Agent().get_keys()
            log.info("The SSH agent has %d key(s)", len(agent_keys))
        except Exception:
            log.info("No SSH agent to ask for keys", exc_info=True)
            agent_keys = ()
        if any(try_key(key, "the agent") for key in agent_keys):
            return
        ssh = Path.home() / ".ssh"
        files = [*identities, *(str(ssh / name) for name in ("id_ed25519", "id_ecdsa", "id_rsa"))]
        for path in dict.fromkeys(files):
            if Path(path).is_file():
                key = load_key(path, batch)
                if key is not None and try_key(key, path):
                    return
    if not batch and "keyboard-interactive" in allowed:
        def answer(_title, _instructions, prompts):
            answers = []
            for text, _echo in prompts:
                value = ask(text.strip() or f"{user}@{hostname}'s password:")
                if value is None:
                    raise Failure("Login cancelled")
                answers.append(value)
            return answers
        try:
            transport.auth_interactive(user, answer)
            if transport.is_authenticated():
                return
        except paramiko.AuthenticationException:
            pass
        except paramiko.SSHException:
            pass
    if not batch and "password" in allowed:
        for _ in range(3):
            password = ask(f"{user}@{hostname}'s password: ")
            if password is None:
                raise Failure("Login cancelled")
            try:
                transport.auth_password(user, password)
                if transport.is_authenticated():
                    return
            except paramiko.AuthenticationException:
                continue
    raise Failure(f"{user}@{hostname}: Permission denied ({','.join(allowed)}).")


def alive(pid):
    if not pid:
        return True
    if WINDOWS:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x00100000, False, pid)     # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102     # WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run_master(argv):
    """Log in, tell the starting command "ready" on stdout, then serve commands until told
    to exit, the server goes away, or the app that started it does."""
    import paramiko
    flags, values, options, rest = parse(argv)
    starter, owner = (int(os.environ.get(name) or 0) for name in ("TSUNAMI_NG_SSH_STARTER", "TSUNAMI_NG_SSH_OWNER"))
    # Until logged in, give up when the command that started this does (Cancel stops it).
    started = threading.Event()

    def watch_starter():
        while not started.wait(0.5):
            if not alive(starter):
                os._exit(1)
    threading.Thread(target=watch_starter, daemon=True).start()
    try:
        hostname, user, port, identities = resolve(rest[0], values, options)
        batch = options.get("batchmode", "no").lower() == "yes"
        timeout = float(options.get("connecttimeout") or 30)
        try:
            sock = socket.create_connection((hostname, port), timeout=timeout)
        except OSError as error:
            raise Failure(f"ssh: connect to host {hostname} port {port}: {error.strerror or error}") from None
        transport = paramiko.Transport(sock, default_window_size=WINDOW)
        try:
            transport.start_client(timeout=timeout)
        except paramiko.SSHException as error:
            raise Failure(f"ssh: {hostname}: {error}") from None
        check_host_key(transport, hostname, port, batch)
        authenticate(transport, hostname, user, identities, batch)
        transport.set_keepalive(int(options.get("serveraliveinterval") or 15))
        master = Master(transport, values["S"], owner)
    except Failure as error:
        log.info("Login failed: %s", error)
        print(error, file=sys.stderr, flush=True)
        return 255
    except Exception as error:
        log.info("Login failed", exc_info=True)
        print(f"ssh: {error}", file=sys.stderr, flush=True)
        return 255
    log.info("Logged in to %s; serving commands from %s", rest[0], values["S"])
    started.set()
    print("ready", flush=True)
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    master.serve()
    return 0


def send_json(sock, value):
    sock.sendall(json.dumps(value).encode() + b"\n")


def read_line(sock, limit=65536):
    data = bytearray()
    while not data.endswith(b"\n"):
        chunk = sock.recv(1)
        if not chunk:
            raise EOFError
        data += chunk
        if len(data) > limit:
            raise ValueError("Request too long")
    return json.loads(data)


def read_exact(sock, length):
    data = bytearray()
    while len(data) < length:
        chunk = sock.recv(min(length - len(data), 1 << 20))
        if not chunk:
            raise EOFError
        data += chunk
    return bytes(data)


def relay(one, other):
    """Copy between a socket and a channel, both ways, until both are done."""
    def copy(source, target):
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    break
                target.sendall(data)
        except (OSError, EOFError):
            pass
        try:
            if isinstance(target, socket.socket):
                target.shutdown(socket.SHUT_WR)
            else:
                target.shutdown_write()
        except (OSError, EOFError):
            pass
    threads = [threading.Thread(target=copy, args=pair, daemon=True) for pair in ((one, other), (other, one))]
    for thread in threads:
        thread.start()

    def finish():
        for thread in threads:
            thread.join()
        for end in (one, other):
            try:
                end.close()
            except OSError:
                pass
    threading.Thread(target=finish, daemon=True).start()


class Master:
    def __init__(self, transport, control, owner):
        self.transport, self.control, self.owner = transport, Path(control), owner
        self.token = secrets.token_hex(32)
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(32)
        self.local_forwards = {}    # local port -> listening socket
        self.remote_forwards = {}   # server port -> local port
        self.stopping = threading.Event()
        partial = self.control.with_name(self.control.name + ".new")
        partial.write_text(f"{self.listener.getsockname()[1]} {self.token}\n", encoding="ascii")
        os.replace(partial, self.control)

    def serve(self):
        self.listener.settimeout(0.5)
        try:
            while not self.stopping.is_set() and self.transport.is_active() and alive(self.owner):
                try:
                    connection, _ = self.listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                connection.settimeout(None)
                threading.Thread(target=self.handle, args=(connection,), daemon=True).start()
        finally:
            log.info("Master stopping: %s", "asked to exit" if self.stopping.is_set() else
                     "the connection closed" if not self.transport.is_active() else
                     "the app that started it is gone" if not alive(self.owner) else "the listener failed")
            self.listener.close()
            for listener in self.local_forwards.values():
                listener.close()
            self.transport.close()
            try:
                self.control.unlink()
            except OSError:
                pass

    def handle(self, connection):
        """One request; a command (exec) or upload (put) keeps the connection, and closes it."""
        try:
            request = read_line(connection)
            if not hmac.compare_digest(str(request.get("token", "")), self.token):
                connection.close()
                return
            operation = request.get("op")
            log.debug("Request %s", {key: value for key, value in request.items() if key != "token"}
                      if operation != "exec" else "exec")
            if operation == "exec":
                return self.run(connection, request)
            if operation == "put":
                return self.put(connection, request)
            reply = {"ok": True}
            if operation == "check":
                reply["pid"] = os.getpid()
            elif operation == "exit":
                self.stopping.set()
            elif operation == "forward-L":
                self.forward_local(int(request["listen"]), request["host"], int(request["port"]))
            elif operation == "cancel-L":
                listener = self.local_forwards.pop(int(request["listen"]), None)
                if listener is not None:
                    listener.close()
            elif operation == "forward-R":
                reply["port"] = self.forward_remote(int(request["listen"]), int(request["port"]))
            elif operation == "cancel-R":
                if self.remote_forwards.pop(int(request["listen"]), None) is not None:
                    self.transport.cancel_port_forward("127.0.0.1", int(request["listen"]))
            elif operation == "mkdir":
                with self.transport.open_sftp_client() as sftp:
                    sftp.mkdir(request["path"])
            else:
                reply = {"ok": False, "error": f"Unknown request {operation!r}"}
            send_json(connection, reply)
        except Exception as error:
            log.info("Request failed", exc_info=True)
            try:
                send_json(connection, {"ok": False, "error": str(error) or type(error).__name__})
            except OSError:
                pass
        connection.close()

    def run(self, connection, request):
        log.debug("Running %s%s", "subsystem " if request.get("subsystem") else "", shorten(request["command"]))
        channel = self.transport.open_session()
        if request.get("subsystem"):
            channel.invoke_subsystem(request["command"])
        else:
            channel.exec_command(request["command"])
        send_json(connection, {"ok": True})
        lock = threading.Lock()

        def send(kind, data):
            with lock:
                connection.sendall(struct.pack(">BI", kind, len(data)) + data)

        def pump(receive, kind):
            try:
                while True:
                    data = receive(65536)
                    if not data:
                        break
                    send(kind, data)
            except (OSError, EOFError):
                pass

        def feed():
            # stdin from the command; when it goes away (it ended or was killed), so does the channel.
            try:
                while True:
                    kind, length = struct.unpack(">BI", read_exact(connection, 5))
                    data = read_exact(connection, length)
                    if kind == STDIN:
                        channel.sendall(data)
                    elif kind == STDIN_EOF:
                        channel.shutdown_write()
            except (OSError, EOFError, struct.error):
                pass
            channel.close()

        feeder = threading.Thread(target=feed, daemon=True)
        feeder.start()
        pumps = [threading.Thread(target=pump, args=(channel.recv, STDOUT), daemon=True),
                 threading.Thread(target=pump, args=(channel.recv_stderr, STDERR), daemon=True)]
        for thread in pumps:
            thread.start()
        for thread in pumps:
            thread.join()
        status = channel.recv_exit_status()
        log.debug("Command exited with status %s: %s", status, shorten(request["command"], 200))
        try:
            send(EXIT, struct.pack(">i", 255 if status < 0 else status))
            # Done sending, and then closed only once the command has closed its end (and feed
            # has seen it go): on Windows, a socket closed while feed still waits on it can
            # be reset, losing the exit status on its way, and the command then fails (255).
            connection.shutdown(socket.SHUT_WR)
            feeder.join(timeout=10)
        except OSError:
            pass
        connection.close()
        channel.close()

    def put(self, connection, request):
        """Write the size bytes that follow the request to a file on the server."""
        size, remaining = int(request["size"]), int(request["size"])
        error = None
        try:
            with self.transport.open_sftp_client() as sftp, sftp.open(request["path"], "wb") as stream:
                stream.set_pipelined(True)
                while remaining:
                    data = connection.recv(min(remaining, 1 << 20))
                    if not data:
                        raise EOFError("The upload ended early")
                    stream.write(data)
                    remaining -= len(data)
        except Exception as problem:
            log.info("Upload to %s failed", request["path"], exc_info=True)
            error = str(problem) or type(problem).__name__
            while remaining:        # take the rest, so the reply is read where expected
                data = connection.recv(min(remaining, 1 << 20))
                if not data:
                    break
                remaining -= len(data)
        send_json(connection, {"ok": error is None, "error": error, "size": size})
        connection.close()

    def forward_local(self, listen, host, port):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", listen))
        except OSError as error:
            listener.close()
            if error.errno in (98, 48, 10048) or getattr(error, "winerror", None) == 10048:
                raise RuntimeError(f"bind [127.0.0.1]:{listen}: Address already in use") from None
            raise
        listener.listen(16)
        self.local_forwards[listen] = listener

        def accept():
            while True:
                try:
                    client, origin = listener.accept()
                except OSError:
                    return
                try:
                    channel = self.transport.open_channel("direct-tcpip", (host, port), origin)
                except Exception:
                    client.close()
                    continue
                relay(client, channel)
        threading.Thread(target=accept, daemon=True).start()

    def forward_remote(self, listen, local_port):
        def incoming(channel, _origin, server):
            local = self.remote_forwards.get(server[1])
            if local is None:
                channel.close()
                return

            def connect():
                try:
                    relay(socket.create_connection(("127.0.0.1", local), timeout=10), channel)
                except OSError:
                    channel.close()
            threading.Thread(target=connect, daemon=True).start()
        port = self.transport.request_port_forward("127.0.0.1", listen, handler=incoming)
        self.remote_forwards[port] = local_port
        return port


# -- Commands (the clients of the master)

def open_master(control):
    try:
        port, token = Path(control).read_text(encoding="ascii").split()
        sock = socket.create_connection(("127.0.0.1", int(port)), timeout=10)
    except (OSError, ValueError) as error:
        raise Failure(f"Control socket connect({control}): {error}") from None
    sock.settimeout(None)
    return sock, token


def ask_master(control, request):
    sock, token = open_master(control)
    with sock:
        send_json(sock, {**request, "token": token})
        try:
            reply = read_line(sock)
        except (EOFError, OSError, ValueError):
            raise Failure("The SSH master did not answer") from None
    if not reply.get("ok"):
        raise Failure(reply.get("error") or "The SSH master refused the request")
    return reply


def run_command(control, text, subsystem):
    sock, token = open_master(control)
    send_json(sock, {"op": "exec", "command": text, "subsystem": subsystem, "token": token})
    try:
        reply = read_line(sock)
    except (EOFError, OSError, ValueError):
        raise Failure("The SSH master did not answer") from None
    if not reply.get("ok"):
        raise Failure(reply.get("error") or "The SSH master refused the command")
    lock = threading.Lock()

    def send(kind, data=b""):
        with lock:
            sock.sendall(struct.pack(">BI", kind, len(data)) + data)

    def feed():
        try:
            stdin = sys.stdin.fileno() if sys.stdin is not None else None
        except (OSError, ValueError):
            stdin = None
        try:
            while stdin is not None:
                data = os.read(stdin, 65536)
                if not data:
                    break
                send(STDIN, data)
            send(STDIN_EOF)
        except OSError:
            pass
    threading.Thread(target=feed, daemon=True).start()
    outputs = {STDOUT: sys.stdout.buffer, STDERR: sys.stderr.buffer}
    try:
        while True:
            kind, length = struct.unpack(">BI", read_exact(sock, 5))
            data = read_exact(sock, length)
            if kind == EXIT:
                return struct.unpack(">i", data)[0]
            stream = outputs.get(kind)
            if stream is not None:
                stream.write(data)
                stream.flush()
    except (EOFError, OSError, struct.error):
        return 255


def start_master(argv):
    """ssh -M -N -f: start a master in the background and wait until it is logged in."""
    options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
               "env": {**os.environ, "TSUNAMI_NG_SSH_STARTER": str(os.getpid()),
                       "TSUNAMI_NG_SSH_OWNER": str(os.getppid())}}
    if WINDOWS:
        options["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                                    | subprocess.CREATE_NO_WINDOW)
    else:
        options["start_new_session"] = True
    process = subprocess.Popen([*command("ssh"), MASTER_FLAG, *argv], **options)
    if process.stdout.readline().strip() == b"ready":
        return 0
    message = process.stderr.read().decode("utf-8", "replace").strip()
    process.wait()
    raise Failure(message or "SSH login failed")


def ssh(argv):
    flags, values, options, rest = parse(argv)
    if not rest:
        raise Failure("usage: ssh [options] -- destination [command]")
    target, words = rest[0], rest[1:]
    if "G" in flags:
        hostname, user, port, _ = resolve(target, values, options)
        print(f"hostname {hostname}\nuser {user}\nport {port}")
        return 0
    control = values.get("S") or options.get("controlpath")
    if not control:
        raise Failure("This ssh only works through a master: give -S CONTROL")
    if "M" in flags:
        return start_master(argv)
    operation = values.get("O")
    if operation in ("check", "exit"):
        reply = ask_master(control, {"op": operation})
        if operation == "check":
            print(f"Master running (pid={reply.get('pid')})", file=sys.stderr)
        return 0
    if operation in ("forward", "cancel"):
        kind = "L" if "L" in values else "R"
        parts = values[kind].split(":")
        if len(parts) != 4:
            raise Failure(f"Bad forwarding specification '{values[kind]}'")
        listen, host, port = int(parts[1]), parts[2], int(parts[3])
        reply = ask_master(control, {"op": f"{operation}-{kind}", "listen": listen, "host": host, "port": port})
        if operation == "forward" and kind == "R" and listen == 0:
            print(reply["port"])
        return 0
    if operation:
        raise Failure(f"Invalid multiplex command {operation!r}")
    if not words:
        raise Failure("This ssh needs a command to run")
    return run_command(control, " ".join(words), "s" in flags)


def sftp(argv):
    """sftp -b -: mkdir and put, one per line, stopping at the first that fails."""
    flags, values, options, rest = parse(argv)
    control = options.get("controlpath") or values.get("S")
    if values.get("b") != "-" or not control:
        raise Failure("This sftp only runs batches from stdin (-b -) through a master (-o ControlPath)")
    for line in sys.stdin.read().splitlines():
        words = shlex.split(line, comments=True)
        if not words:
            continue
        if words[0] == "mkdir" and len(words) == 2:
            ask_master(control, {"op": "mkdir", "path": words[1]})
        elif words[0] == "put" and len(words) == 3:
            local = Path(words[1])
            size = local.stat().st_size
            sock, token = open_master(control)
            with sock, open(local, "rb") as stream:
                send_json(sock, {"op": "put", "path": words[2], "size": size, "token": token})
                while True:
                    data = stream.read(1 << 20)
                    if not data:
                        break
                    sock.sendall(data)
                reply = read_line(sock)
            if not reply.get("ok"):
                raise Failure(f"sftp: put {words[1]}: {reply.get('error')}")
        else:
            raise Failure(f"sftp: unsupported batch command: {line}")
    return 0


def main(argv):
    if argv and argv[0] in ("ssh", "sftp"):
        tool, argv = argv[0], argv[1:]
    else:
        print("usage: tsunami_sshmux.py ssh|sftp ARGUMENTS", file=sys.stderr)
        return 2
    master = tool == "ssh" and bool(argv) and argv[0] == MASTER_FLAG
    tsunami_debug.setup(f"{tool} master" if master else tool)
    try:
        if master:
            return run_master(argv[1:])
        return ssh(argv) if tool == "ssh" else sftp(argv)
    except Failure as error:
        tsunami_debug.log.info("%s failed: %s", tool, error)
        print(error, file=sys.stderr, flush=True)
        return 255


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
