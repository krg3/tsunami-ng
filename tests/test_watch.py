"""Tests of tsunami-ng-watch that need no server: python3 -m unittest discover -s tests"""
import email
import email.policy
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if os.name == "nt":
    raise unittest.SkipTest("tsunami-ng-watch is not part of the Windows app")

import tsunami_folders
from tsunami_folders import Folder, linux_filesystem, mac_filesystem, signature
import tsunami_notify
from tsunami_notify import Apprise, Event, Mail, MailSettings, Notifier, addresses, compose, send
from tsunami_profiles import Connection, ServerProfiles
import tsunami_watch
from tsunami_watch import ConfigProblem, Memory, Sender, read_settings


class Scratch(unittest.TestCase):
    def setUp(self):
        self.dir = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.messages = []

    def log(self, message, details=""):
        self.messages.append(message)


class FilesystemTests(unittest.TestCase):
    def test_linux(self):
        mounts = ("22 1 8:2 / / rw shared:1 - ext4 /dev/sda2 rw\n"
                  "30 22 0:40 / /mnt/my\\040share rw - cifs //nas/x rw\n"
                  "31 22 0:41 / /mnt/my\\040share/inner rw - nfs4 nas:/y rw\n")
        self.assertEqual(linux_filesystem("/home/x", mounts), "ext4")
        self.assertEqual(linux_filesystem("/mnt/my share/a", mounts), "cifs")
        self.assertEqual(linux_filesystem("/mnt/my share/inner", mounts), "nfs4")
        self.assertEqual(linux_filesystem("/mnt/my shared", mounts), "ext4")

    def test_mac(self):
        head = "Filesystem 512-blocks Used Available Capacity Mounted on\n"
        mounts = ("/dev/disk3s1 on /System/Volumes/Data (apfs, local, journaled)\n"
                  "//me@nas/Some%20Share on /Volumes/Some Share (smbfs, nodev, nosuid)\n")
        self.assertEqual(mac_filesystem(head + "/dev/disk3s1 1 1 1 5% /System/Volumes/Data\n", mounts), "apfs")
        self.assertEqual(mac_filesystem(head + "//me@nas/Some%20Share 1 1 1 5% /Volumes/Some Share\n", mounts),
                         "remote")
        self.assertEqual(mac_filesystem("", mounts), "")


class FolderTests(Scratch):
    def folder(self, **options):
        options.setdefault("method", "scan")
        self.done = {}
        return Folder(self.dir, self.log, lambda: None, lambda name, found: self.done.get(name) == found,
                      **{"settle": 10, "interval": 5, **options})

    def test_waits_until_a_file_stops_changing(self):
        folder, path = self.folder(), self.dir / "a.bin"
        path.write_bytes(b"1")
        self.assertEqual(folder.poll(100), [])
        path.write_bytes(b"12")
        self.assertEqual(folder.poll(110.1), [])        # changed since: the wait starts over
        self.assertEqual(folder.poll(115), [])
        self.assertEqual(folder.poll(120.2), [("a.bin", path, signature(path))])

    def test_skips_what_it_should(self):
        for name in (".hidden", "x.part", "~$doc.docx", "sub/ok", ".git/no", "busy.iso", "busy.iso.crdownload",
                     "ok", ".ok.tsunami-ng-part"):
            path = self.dir / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("x")
        os.symlink(self.dir / "ok", self.dir / "link")
        folder = self.folder()
        folder.poll(100)
        self.assertEqual(sorted(name for name, _, _ in folder.poll(111)), ["ok", "sub/ok"])
        flat = self.folder(recursive=False)
        flat.poll(100)
        self.assertEqual([name for name, _, _ in flat.poll(111)], ["ok"])

    def test_empty_files_wait_longer(self):
        (self.dir / "empty").touch()
        folder = self.folder()
        folder.poll(100)
        self.assertEqual(folder.poll(111), [])
        self.assertEqual(len(folder.poll(161)), 1)

    def test_known_files_are_left_alone_until_they_change(self):
        path = self.dir / "a"
        path.write_text("x")
        folder = self.folder()
        self.done["a"] = signature(path)
        folder.poll(100)
        self.assertEqual(folder.poll(111), [])
        path.write_text("longer")
        folder.poll(120)
        self.assertEqual(len(folder.poll(131)), 1)

    def test_folder_that_comes_and_goes(self):
        folder = self.folder()
        shutil.rmtree(self.dir)
        self.assertEqual(folder.poll(100), [])
        self.assertTrue(folder.missing)
        self.dir.mkdir()
        (self.dir / "a").write_text("x")
        folder.poll(131)
        self.assertEqual(len(folder.poll(142)), 1)

    @unittest.skipIf(tsunami_folders.Observer is None, "watchdog is not installed")
    def test_events(self):
        woken = threading.Event()
        folder = Folder(self.dir, self.log, woken.set, lambda name, found: False, settle=1, method="events")
        self.addCleanup(folder.detach)
        folder.poll(time.monotonic())
        self.assertIsNotNone(folder.observer, self.messages)
        folder.scan_at = float("inf")       # only events may find it
        time.sleep(0.5)
        outside = Path(tempfile.mkdtemp(dir=self.dir.parent))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / "deep").mkdir()
        (outside / "deep" / "b").write_text("x")
        (self.dir / "a").write_text("x")
        os.rename(outside / "deep", self.dir / "deep")
        found, end = set(), time.monotonic() + 15
        while len(found) < 2 and time.monotonic() < end:
            woken.wait(0.1)
            found |= {name for name, _, _ in folder.poll(time.monotonic())}
        self.assertEqual(found, {"a", "deep/b"})


class SettingsTests(Scratch):
    def read(self, text, mode=0o600):
        path = self.dir / "watch.conf"
        path.write_text(text)
        path.chmod(mode)
        return read_settings(path, self.dir)

    WATCH = "[one]\nfolder = /data/out\nserver = me@host\nremote = in\n"
    MAIL = "[email]\nserver = mx\nfrom = A <a@x.org>\nto = b@x.org, C <c@y.org>\n"

    def test_defaults_and_saved_servers(self):
        ServerProfiles(self.dir).save("My Server", Connection("10.0.0.1", "kim", 2222))
        watches = self.read(self.WATCH + "[two]\nfolder=/data/b\nserver=My Server\nremote=~/x\naction=move").watches
        self.assertEqual((watches[0].connection.target, watches[0].move, watches[0].verify), ("me@host", False, True))
        self.assertEqual((watches[1].connection.ssh_port, watches[1].remote, watches[1].move), (2222, "x", True))

    def test_mistakes_are_named(self):
        for text, message in (
                ("", "No folders"), ("[one]\nfolder=/x\n", "server: is missing"),
                (self.WATCH + "acton = move", "acton: is not a setting"),
                (self.WATCH + "action = mvoe", "'mvoe' is not one of"),
                (self.WATCH.replace("me@host", "No Such Server"), "neither a saved server"),
                (self.WATCH.replace("/data/out", "~") + "action = move", "will not move everything"),
                (self.WATCH + "[two]\nfolder=/data/out/sub\nserver=h\nremote=y\naction=move", "moves them away"),
                (self.WATCH + self.MAIL + "username = u", "password: is missing"),
                (self.WATCH + self.MAIL + "username=u\npassword=p\nsecurity=none", "must be starttls or tls"),
                (self.WATCH + self.MAIL.replace("b@x.org", "nobody"), "not a valid to address")):
            with self.subTest(message), self.assertRaisesRegex(ConfigProblem, message):
                self.read(text)

    def test_password_must_be_private(self):
        text = self.WATCH + self.MAIL + "username = u\npassword = p%1#;x"
        self.assertEqual(self.read(text).channels[0].settings.password, "p%1#;x")
        with self.assertRaisesRegex(ConfigProblem, "chmod 600"):
            self.read(text, 0o644)

    def test_mail_ports_follow_security(self):
        self.assertEqual(self.read(self.WATCH + self.MAIL).channels[0].settings.port, 587)
        self.assertEqual(self.read(self.WATCH + self.MAIL + "security = tls").channels[0].settings.port, 465)

    def test_example_is_valid_once_uncommented(self):
        lines = [line[1:] if line.startswith(("#    ", "#[")) or line[1:2].isalpha() else line
                 for line in tsunami_watch.EXAMPLE.splitlines()]
        text = "\n".join(line for line in lines if not line.startswith(("password_file", "ca_file")))
        if tsunami_notify.apprise is None:
            text = text.partition("[apprise]")[0]
        settings = self.read(text.replace("My Server", "host")
                             .replace("bottoken/chatid", "123456789:" + "a" * 35 + "/12315544"))
        self.assertEqual(settings.watches[0].ignore, tsunami_folders.DEFAULT_IGNORE)
        self.assertEqual([channel.reports for channel in settings.channels],
                         ["all"] * (1 if tsunami_notify.apprise is None else 3))


class MailServer(threading.Thread):
    """Just enough SMTP for one message, plain, with STARTTLS or with TLS from the start."""

    def __init__(self, context, security, offer_starttls=True):
        super().__init__(daemon=True)
        self.context, self.security, self.offer = context, security, offer_starttls
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.commands, self.message, self.encrypted = [], b"", False

    def run(self):
        try:
            connection, _ = self.listener.accept()
            connection.settimeout(10)
            if self.security == "tls":
                connection, self.encrypted = self.context.wrap_socket(connection, server_side=True), True
            self.serve(connection)
        except OSError:
            pass
        finally:
            self.listener.close()

    def serve(self, connection):
        stream = connection.makefile("rwb", buffering=0)

        def say(text):
            stream.write(text.encode() + b"\r\n")
        say("220 test")
        while line := stream.readline().decode().strip():
            word = line.split()[0].upper()
            self.commands.append((self.encrypted, line))
            if word == "EHLO":
                say("250-test")
                if not self.encrypted and self.offer:
                    say("250-STARTTLS")
                say("250 AUTH PLAIN")
            elif word == "STARTTLS":
                say("220 go")
                connection = self.context.wrap_socket(connection, server_side=True)
                stream, self.encrypted = connection.makefile("rwb", buffering=0), True
            elif word == "AUTH":
                say("235 ok")
            elif word == "DATA":
                say("354 go")
                while (data := stream.readline()) != b".\r\n":
                    self.message += data
                say("250 ok")
            elif word == "QUIT":
                say("221 bye")
                return
            else:
                say("250 ok")


@unittest.skipIf(shutil.which("openssl") is None, "openssl makes the test certificate")
class MailTests(Scratch):
    def setUp(self):
        super().setUp()
        self.cert = self.dir / "cert.pem"
        key = self.dir / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", self.cert,
                        "-days", "2", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
                       check=True, capture_output=True)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(self.cert, key)

    def settings(self, port, security, **options):
        options = {"username": "user", "password": "secret", "ca_file": str(self.cert), **options}
        return MailSettings("localhost", "Tsunami <from@example.com>", addresses("to@example.com, b@example.org", "to"),
                            security, port, **options)

    def test_starttls_and_tls_with_login(self):
        for security in ("starttls", "tls"):
            with self.subTest(security):
                server = MailServer(self.context, security)
                server.start()
                settings = self.settings(server.port, security)
                send(settings, compose(settings, [Event("w", "srv", "a.bin", "/in/a.bin", 10)]))
                server.join(5)
                login = [encrypted for encrypted, line in server.commands if line.startswith("AUTH")]
                self.assertEqual(login, [True])
                mail_from = [encrypted for encrypted, line in server.commands if line.upper().startswith("MAIL")]
                self.assertEqual(mail_from, [True])
                self.assertEqual(sum(line.upper().startswith("RCPT") for _, line in server.commands), 2)
                message = email.message_from_bytes(server.message, policy=email.policy.default)
                self.assertEqual([part.get_content_type() for part in message.iter_parts()],
                                 ["text/plain", "text/html"])

    def test_refuses_to_send_in_the_clear(self):
        server = MailServer(self.context, "starttls", offer_starttls=False)
        server.start()
        settings = self.settings(server.port, "starttls")
        with self.assertRaises(OSError):
            send(settings, compose(settings, [Event("w", "srv", "a")]))
        server.join(5)
        self.assertFalse([line for _, line in server.commands if line.startswith(("AUTH", "MAIL", "mail"))])

    def test_refuses_an_unknown_certificate(self):
        server = MailServer(self.context, "tls")
        server.start()
        settings = self.settings(server.port, "tls", ca_file="")
        with self.assertRaises(ssl.SSLCertVerificationError):
            send(settings, compose(settings, [Event("w", "srv", "a")]))

    def test_unsent_reports_survive_a_restart(self):
        with socket.create_server(("127.0.0.1", 0)) as unused:
            port = unused.getsockname()[1]
        first = Notifier(Mail(self.settings(port, "starttls")), self.dir, self.log)
        first.add(Event("w", "srv", "a.bin"))
        self.assertFalse(first.flush())
        first.close()
        server = MailServer(self.context, "starttls")
        server.start()
        second = Notifier(Mail(self.settings(server.port, "starttls")), self.dir, self.log)
        self.assertTrue(second.flush())
        second.close()
        server.join(5)
        self.assertIn(b"a.bin", server.message)
        self.assertEqual(json.loads((self.dir / "email.json").read_text()), [])


class ReportTests(Scratch):
    SETTINGS = MailSettings("mx", "from@example.com", addresses("to@example.com", "to"))

    def test_names_are_escaped_and_cannot_break_headers(self):
        message = compose(self.SETTINGS, [Event("w", "srv", "<b>&\n\udcff.txt", "/in/x", 5, action="Copied")])
        self.assertNotIn("\n", message["Subject"])
        html = message.get_body(("html",)).get_content()
        self.assertNotIn("<b>&", html)
        self.assertIn("&lt;b&gt;&amp;", html)
        message.as_bytes()

    def test_contents(self):
        start = 1_760_000_000
        events = [Event("w", "srv", f"f{n}", f"/in/f{n}", 1 << 20, start + n, start + n + 2, 2, 1 << 19, "Copied",
                        "SHA-256 verified") for n in range(5)]
        totals = tsunami_notify.summarize(events)
        self.assertEqual(totals["seconds"], 6)      # overlapping transfers count once
        text = compose(self.SETTINGS, events).get_body(("plain",)).get_content()
        for part in ("5 files delivered", "1.0 MiB", "512.0 KiB/s", "Started:", "Finished:", "SHA-256 verified"):
            self.assertIn(part, text)

    def test_which_events_are_reported(self):
        good, bad = Event("w", "s", "a"), Event("w", "s", "b", problem="no")
        for reports, count in (("all", 2), ("success", 1), ("failure", 1)):
            folder = self.dir / reports
            folder.mkdir()
            notifier = Notifier(Mail(MailSettings("mx", "a@b.c", addresses("d@e.f", "to"), reports=reports)),
                                folder, self.log)
            notifier.add(good)
            notifier.add(bad)
            self.assertEqual(len(notifier.events), count)


@unittest.skipIf(tsunami_notify.apprise is None, "apprise is not installed")
class AppriseTests(Scratch):
    def serve(self, status):
        got = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(status)
                self.end_headers()

            def log_message(self, *_):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return got, f"json://me:hunter2@127.0.0.1:{server.server_address[1]}/x"

    def test_one_failing_service_does_not_repeat_the_others(self):
        (good, good_url), (_, bad_url) = self.serve(200), self.serve(500)
        notifiers = [Notifier(Apprise(url, "all"), self.dir, self.log) for url in (good_url, bad_url)]
        for notifier in notifiers:
            notifier.add(Event("w", "srv", "a.bin", "/in/a.bin", 5 << 20, 1000, 1010, 10, 1 << 19, "Moved"))
            notifier.flush()
            notifier.close()
        self.assertEqual([notifier.waiting for notifier in notifiers], [False, True])
        self.assertEqual((len(good), good[0]["type"], good[0]["title"]), (1, "success", "Tsunami NG: a.bin moved"))
        for part in ("5.0 MiB in 10s", "512.0 KiB/s", " to "):
            self.assertIn(part, good[0]["message"])
        self.assertNotIn("hunter2", "".join(self.messages))

    def test_bad_addresses_are_refused_without_repeating_them(self):
        with self.assertRaises(ValueError) as caught:
            Apprise("nosuch://token@host", "all")
        self.assertNotIn("token", str(caught.exception))


class FakeSession:
    """Stands in for a connected RemoteSession."""


class SenderTests(Scratch):
    """The rules about what is deleted, kept, retried and remembered, without a connection."""

    def sender(self, text="action = move"):
        self.out, self.events = self.dir / "out", []
        self.out.mkdir()
        conf = self.dir / "watch.conf"
        conf.write_text(f"[w]\nfolder = {self.out}\nserver = me@host\nremote = /in\nsettle = 1\n{text}")
        watch = read_settings(conf, self.dir).watches[0]
        self.memory = Memory(self.dir / "sent.json", self.log)
        sender = Sender(("/bin/false",) * 2 + (Path("/bin/false"),) * 2, watch.connection, self.dir, self.log,
                        self.memory, self.events.append, lambda: None)
        self.addCleanup(sender.close)
        sender.managed = FakeSession()
        sender.managed.close = lambda: None
        sender.managed.target = "me@host"
        sender.session_works = lambda: True
        folder = Folder(self.out, self.log, lambda: None, lambda name, found: self.memory.knows(watch, name, found),
                        method="scan", settle=1)
        folder.poll(0)
        return sender, watch, folder

    def submit(self, sender, watch, folder, name="a.bin"):
        path = self.out / name
        path.write_text("data")
        sender.add(watch, folder, name, path, signature(path))
        item = sender.items["w", name]
        sender.submit(item, 0)
        item.job.begin()
        return item, path

    def check(self, sender, item, local, remote):
        sender.record_check(item.job, local, remote, "")
        if item.job.verified == "Verified":
            sender.remove_originals([item.job])
        sender.collect(0)

    def test_moves_only_after_the_check(self):
        sender, watch, folder = self.sender()
        item, path = self.submit(sender, watch, folder)
        sender.finish_job(item.job)
        sender.collect(0)
        self.assertTrue(path.exists())
        self.check(sender, item, "x", "x")
        self.assertFalse(path.exists())
        self.assertEqual([event.action for event in self.events], ["Moved"])
        self.assertFalse(sender.items)

    def test_keeps_an_original_that_changed_after_the_check(self):
        sender, watch, folder = self.sender()
        item, path = self.submit(sender, watch, folder)
        sender.finish_job(item.job)
        path.write_text("newer data")
        self.check(sender, item, "x", "x")
        self.assertEqual(path.read_text(), "newer data")
        self.assertIn("a.bin", folder.candidates)

    def test_same_file_already_there_is_moved_and_another_is_not(self):
        sender, watch, folder = self.sender()
        item, path = self.submit(sender, watch, folder)
        sender.fail_job(item.job, FileExistsError("Destination already exists: /in/a.bin"))
        self.check(sender, item, "x", "x")
        self.assertFalse(path.exists())
        item, path = self.submit(sender, watch, folder, "b.bin")
        sender.fail_job(item.job, FileExistsError("Destination already exists: /in/b.bin"))
        self.check(sender, item, "x", "y")
        self.assertTrue(path.exists())
        self.assertIn("different file", self.events[-1].problem)
        self.assertTrue(self.memory.knows(watch, "b.bin", signature(path)))

    def test_failures_are_retried_and_reported_once(self):
        sender, watch, folder = self.sender("action = copy")
        item, path = self.submit(sender, watch, folder)
        for attempt in range(5):
            if item.job is None:
                sender.submit(item, 0)
            sender.fail_job(item.job, OSError("disk full"))
            sender.collect(0)
        self.assertEqual(item.attempts, 5)
        self.assertEqual(len([event for event in self.events if "disk full" in event.problem]), 1)

    def test_a_lost_connection_is_not_held_against_the_file(self):
        sender, watch, folder = self.sender("action = copy")
        item, path = self.submit(sender, watch, folder)
        sender.session_works = lambda: False
        sender.fail_job(item.job, RuntimeError("SSH connection failed"))
        sender.collect(0)
        self.assertEqual((item.attempts, item.job, sender.managed), (0, None, None))
        self.assertFalse(self.events)

    def test_emptied_subfolders_go_but_never_the_watched_folder(self):
        sender, watch, folder = self.sender()
        (self.out / "sub" / "deep").mkdir(parents=True)
        item, path = self.submit(sender, watch, folder, "sub/deep/a")
        sender.finish_job(item.job)
        self.check(sender, item, "x", "x")
        self.assertFalse((self.out / "sub").exists())
        self.assertTrue(self.out.is_dir())


class ServiceFileTests(unittest.TestCase):
    def test_units(self):
        unit = tsunami_watch.systemd_unit(["/usr/bin/python3", "/a b/x%y"])
        self.assertIn('ExecStart="/usr/bin/python3" "/a b/x%%y"', unit)
        self.assertIn(b"<string>/a b</string>", tsunami_watch.launchd_agent(["/a b"], Path("/s")))


if __name__ == "__main__":
    unittest.main()
