"""Tests of tsunami_sshmux, the stand-in for OpenSSH on Windows, against an SSH server run here
with Paramiko (commands run in a local shell, SFTP through OpenSSH's sftp-server). Skipped
without Paramiko: python3 -m unittest discover -s tests"""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from threading import Event
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import paramiko
except ImportError:
    paramiko = None

SFTP_SERVER = next((path for path in ("/usr/lib/openssh/sftp-server", "/usr/libexec/sftp-server",
                                      "/usr/lib/ssh/sftp-server") if Path(path).is_file()), None)
PASSWORD = "correct horse"

ASKPASS = """#!/usr/bin/env python3
import os, sys
log = os.environ["TEST_ASKPASS_LOG"]
with open(log, "a") as stream:
    stream.write(os.environ.get("SSH_ASKPASS_PROMPT", "secret") + ": " + sys.argv[1].splitlines()[0] + "\\n")
print("yes" if os.environ.get("SSH_ASKPASS_PROMPT") == "confirm" else os.environ["TEST_ASKPASS_ANSWER"])
"""


def relay(one, other):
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
            target.shutdown_write() if hasattr(target, "shutdown_write") else target.shutdown(socket.SHUT_WR)
        except (OSError, EOFError):
            pass
    for pair in ((one, other), (other, one)):
        threading.Thread(target=copy, args=pair, daemon=True).start()


class Server(paramiko.ServerInterface if paramiko else object):
    """Password logins; commands and sftp-server run here with HOME set to home."""

    def __init__(self, home):
        self.home = home
        self.forwards = {}
        self.transport = None

    def get_allowed_auths(self, username):
        return "password"

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if password == PASSWORD else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_direct_tcpip_request(self, chanid, origin, destination):
        def connect():
            channel = self.transport.accept(10)
            if channel is not None:
                relay(socket.create_connection(destination), channel)
        threading.Thread(target=connect, daemon=True).start()
        return paramiko.OPEN_SUCCEEDED

    def check_port_forward_request(self, address, port):
        listener = socket.socket()
        listener.bind(("127.0.0.1", port))
        listener.listen(4)
        port = listener.getsockname()[1]
        self.forwards[port] = listener

        def accept():
            while True:
                try:
                    client, origin = listener.accept()
                except OSError:
                    return
                channel = self.transport.open_forwarded_tcpip_channel(origin, ("127.0.0.1", port))
                relay(client, channel)
        threading.Thread(target=accept, daemon=True).start()
        return port

    def cancel_port_forward_request(self, address, port):
        listener = self.forwards.pop(port, None)
        if listener:
            listener.close()

    def check_channel_exec_request(self, channel, command):
        self.spawn(channel, ["sh", "-c", command.decode()])
        return True

    def check_channel_subsystem_request(self, channel, name):
        if name != "sftp" or not SFTP_SERVER:
            return False
        self.spawn(channel, [SFTP_SERVER])
        return True

    def spawn(self, channel, command):
        process = subprocess.Popen(command, cwd=self.home, env={**os.environ, "HOME": str(self.home)},
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def feed():
            try:
                while True:
                    data = channel.recv(65536)
                    if not data:
                        break
                    process.stdin.write(data)
                    process.stdin.flush()
            except (OSError, EOFError):
                pass
            try:
                process.stdin.close()
            except OSError:
                pass

        def pump(stream, send):
            while True:
                data = stream.read1(65536)
                if not data:
                    break
                send(data)

        def run():
            threads = [threading.Thread(target=pump, args=(process.stdout, channel.sendall), daemon=True),
                       threading.Thread(target=pump, args=(process.stderr, channel.sendall_stderr), daemon=True)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            channel.send_exit_status(process.wait())
            channel.close()
        threading.Thread(target=feed, daemon=True).start()
        threading.Thread(target=run, daemon=True).start()


@unittest.skipUnless(paramiko and SFTP_SERVER and os.name != "nt", "needs Paramiko and OpenSSH's sftp-server")
class Multiplexer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.host_key = paramiko.RSAKey.generate(2048)

    def setUp(self):
        self.scratch = Path(tempfile.mkdtemp(prefix="tsunami-sshmux-test-"))
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.client_home = self.scratch / "client"
        self.server_home = self.scratch / "server"
        self.client_home.mkdir()
        self.server_home.mkdir()
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        self.transports = []
        threading.Thread(target=self.serve, daemon=True).start()
        self.addCleanup(self.stop)
        askpass = self.scratch / "askpass.py"
        askpass.write_text(ASKPASS)
        askpass.chmod(0o755)
        self.askpass_log = self.scratch / "askpass.log"
        self.env = {"HOME": str(self.client_home), "TEST_ASKPASS_LOG": str(self.askpass_log),
                    "TEST_ASKPASS_ANSWER": PASSWORD}
        self.saved = {key: os.environ.get(key) for key in self.env}
        os.environ.update(self.env)
        self.askpass = askpass

    def serve(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            transport = paramiko.Transport(connection)
            transport.add_server_key(self.host_key)
            server = Server(self.server_home)
            server.transport = transport
            self.transports.append(transport)
            transport.start_server(server=server)

    def stop(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.listener.close()
        for transport in self.transports:
            transport.close()

    def session(self):
        import tsunami_ssh
        self.addCleanup(setattr, tsunami_ssh, "SSH", tsunami_ssh.SSH)
        self.addCleanup(setattr, tsunami_ssh, "SFTP", tsunami_ssh.SFTP)
        from tsunami_sshmux import command
        tsunami_ssh.SSH, tsunami_ssh.SFTP = command("ssh"), command("sftp")
        session = tsunami_ssh.RemoteSession("kim@127.0.0.1", 46224, Path("/x/tsunamid"), Path("/x/tsunami"),
                                            ssh_port=self.port)
        session.authenticate(Event(), self.askpass)
        self.addCleanup(session.close)
        return session

    def test_login_asks_for_host_key_then_password(self):
        session = self.session()
        asked = self.askpass_log.read_text().splitlines()
        self.assertTrue(asked[0].startswith("confirm: The authenticity of host"), asked)
        self.assertEqual(asked[1], "secret: kim@127.0.0.1's password: ")
        known = (self.client_home / ".ssh" / "known_hosts").read_text()
        self.assertIn(f"[127.0.0.1]:{self.port} ssh-rsa ", known)
        # The second login knows the host, and asks only for the password.
        self.askpass_log.unlink()
        session.close()
        self.session()
        self.assertEqual(len(self.askpass_log.read_text().splitlines()), 1)

    def test_wrong_password_fails(self):
        os.environ["TEST_ASKPASS_ANSWER"] = "wrong"
        with self.assertRaises(RuntimeError) as caught:
            self.session()
        self.assertIn("Permission denied", str(caught.exception))

    def test_commands_with_input_output_and_status(self):
        from tsunami_ssh import run_client
        session = self.session()
        output, errors = run_client(session.ssh("echo out; echo err >&2; printf %s \"$HOME\""), Event(), timeout=20)
        self.assertEqual(output, f"out\n{self.server_home}".encode())
        self.assertEqual(errors, "err")
        output, _ = run_client(session.ssh("tr a-z A-Z"), Event(), input_data=b"piped\n", timeout=20)
        self.assertEqual(output, b"PIPED\n")
        with self.assertRaisesRegex(RuntimeError, "nope"):
            run_client(session.ssh("echo nope >&2; exit 3"), Event(), timeout=20)

    def test_sftp_listing(self):
        (self.server_home / "folder").mkdir()
        (self.server_home / "file.txt").write_text("12345")
        session = self.session()
        session.host = "127.0.0.1"
        directory, entries = session.list(".", Event())
        self.assertEqual(directory, str(self.server_home))
        names = {name: (size, is_directory) for name, size, is_directory, _ in entries}
        self.assertEqual(names["file.txt"], (5, False))
        self.assertTrue(names["folder"][1])
        # Later listings and changes go through the same SFTP session.
        process = session.sftp.process
        _, entries = session.make_directory("made", ".", Event())
        self.assertIn("made", [name for name, *_ in entries])
        self.assertIs(session.sftp.process, process)

    def test_forwarding_both_ways(self):
        from tsunami_ssh import run_client
        session = self.session()
        echo = socket.socket()
        echo.bind(("127.0.0.1", 0))
        echo.listen(4)

        def answer():
            for _ in range(2):
                connection, _ = echo.accept()
                with connection:
                    connection.sendall(b"hello " + connection.recv(100))
        threading.Thread(target=answer, daemon=True).start()
        # Local: a port here reaches the echo service through the server.
        with session.forward_download(Event(), echo.getsockname()[1]) as port:
            with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
                connection.sendall(b"local")
                self.assertEqual(connection.recv(100), b"hello local")
        # Remote: a port on the server reaches the echo service here.
        with session.forward_remote(echo.getsockname()[1], Event()) as remote_port:
            output, _ = run_client(session.ssh(
                f"python3 -c 'import socket; s = socket.create_connection((\"127.0.0.1\", {remote_port})); "
                f"s.sendall(b\"remote\"); print(s.recv(100).decode())'"), Event(), timeout=20)
            self.assertEqual(output.strip(), b"hello remote")

    def test_programs_are_installed_with_sftp_batch(self):
        import tsunami_release
        session = self.session()
        folder = self.scratch / "build"
        folder.mkdir()
        for program in tsunami_release.PROGRAMS:
            (folder / program).write_text(f"#!/bin/sh\necho {program}\n")
        release = tsunami_release.load_release(folder, allow_unsigned=True)
        session.release = lambda cancel: release
        name = session.programs(Event())
        installed = self.server_home / ".tsunami-ng" / name / "tsunamid"
        self.assertEqual(installed.read_text(), "#!/bin/sh\necho tsunamid\n")
        self.assertTrue(os.access(installed, os.X_OK))

    def test_check_and_exit(self):
        session = self.session()
        from tsunami_ssh import SSH     # as session() set it
        check = [*SSH, *session.ssh_options, "-S", session.control, "-O", "check", "--", session.target]
        self.assertEqual(subprocess.run(check, capture_output=True).returncode, 0)
        session.close()
        self.assertNotEqual(subprocess.run(check, capture_output=True).returncode, 0)

    def lose_connection(self):
        """Drop every SSH connection from the server's side, as a network change does."""
        for transport in self.transports:
            transport.close()
        self.transports.clear()

    def test_listing_logs_in_again_after_the_connection_is_lost(self):
        (self.server_home / "file.txt").write_text("12345")
        session = self.session()
        session.list(".", Event())
        self.lose_connection()
        _, entries = session.list(".", Event())
        self.assertIn("file.txt", [name for name, *_ in entries])
        self.assertEqual(session.logins, 2)
        # The new login asked for the password again, through the same program.
        self.assertEqual(self.askpass_log.read_text().count("password"), 2)

    def test_change_is_not_repeated_after_the_connection_is_lost(self):
        session = self.session()
        session.list(".", Event())
        self.lose_connection()
        with self.assertRaisesRegex(RuntimeError, "opened again"):
            session.make_directory("made", ".", Event())
        self.assertFalse((self.server_home / "made").exists())
        # The connection works again for what comes next.
        _, entries = session.make_directory("made", ".", Event())
        self.assertIn("made", [name for name, *_ in entries])

    def test_guarded_action_ends_in_reconnected(self):
        import tsunami_ssh
        from tsunami_ssh import run_client
        session = self.session()
        self.lose_connection()
        with self.assertRaises(tsunami_ssh.Reconnected):
            session.guarded(Event(), lambda: run_client(session.ssh("true"), Event(), timeout=20))
        output, _ = run_client(session.ssh("echo back"), Event(), timeout=20)
        self.assertEqual(output, b"back\n")
        # A failure of the action's own, with the connection fine, is left as it is.
        with self.assertRaisesRegex(RuntimeError, "nope"):
            session.guarded(Event(), lambda: run_client(session.ssh("echo nope >&2; exit 3"), Event(), timeout=20))
        self.assertEqual(session.logins, 2)

    def test_refused_login_again_is_not_retried(self):
        import tsunami_ssh
        session = self.session()
        self.lose_connection()
        os.environ["TEST_ASKPASS_ANSWER"] = "wrong"
        with self.assertRaisesRegex(RuntimeError, "logging in again failed.*Permission denied"):
            session.list(".", Event())
        self.assertTrue(session.lost)
        os.environ["TEST_ASKPASS_ANSWER"] = PASSWORD
        session.list(".", Event())
        self.assertFalse(session.lost)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(paramiko, "needs Paramiko")
class Target(unittest.TestCase):
    def resolve(self, target, windows, config=""):
        from unittest import mock
        import tsunami_sshmux
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "config"
            path.write_text(config)
            with mock.patch.object(tsunami_sshmux, "WINDOWS", windows), \
                    mock.patch.object(tsunami_sshmux.getpass, "getuser", return_value="Kyle"):
                return tsunami_sshmux.resolve(target, {"F": str(path)}, {})

    def test_local_user_name_in_lower_case_on_windows_as_openssh_has_it(self):
        self.assertEqual(self.resolve("example.com", True)[1], "kyle")
        self.assertEqual(self.resolve("example.com", False)[1], "Kyle")

    def test_given_or_configured_user_name_kept_as_it_is(self):
        self.assertEqual(self.resolve("Admin@example.com", True)[1], "Admin")
        config = "Host example.com\n    User Deploy\n    Port 2222\n"
        self.assertEqual(self.resolve("example.com", True, config)[1:3], ("Deploy", 2222))
