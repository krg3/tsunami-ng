"""Tests of signed builds and of how a server gets the programs to run, with the server's
shell run here instead of over SSH: python3 -m unittest discover -s tests"""
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
from threading import Event
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tsunami_release
from tsunami_release import Manifest, ReleaseError, candidates, load_release
import tsunami_ssh
from tsunami_ssh import RemoteSession

FAKE_SFTP = """#!/bin/sh
# Stands in for sftp -b -: runs mkdir and put against $FAKE_HOME.
while read -r command first second; do
    first=${first#\\"}; first=${first%\\"}; second=${second#\\"}; second=${second%\\"}
    case $command in
        mkdir) mkdir "$FAKE_HOME/$first" ;;
        put) cp "$first" "$FAKE_HOME/$second" ;;
    esac
done
"""


def gpg(home, *arguments, data=None):
    return subprocess.run(["gpg", "--homedir", str(home), "--batch", "--quiet", *arguments], input=data,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout


@unittest.skipUnless(shutil.which("gpg") and shutil.which("gpgv"), "needs gpg and gpgv")
class Releases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = Path(tempfile.mkdtemp(prefix="tsunami-release-test-"))
        cls.keys = {}
        for name in ("release", "other"):
            home = cls.scratch / f"gnupg-{name}"
            home.mkdir(mode=0o700)
            gpg(home, "--pinentry-mode", "loopback", "--passphrase", "", "--quick-generate-key",
                f"test {name}", "ed25519", "sign", "never")
            keyring = cls.scratch / f"{name}.gpg"
            keyring.write_bytes(gpg(home, "--export"))
            cls.keys[name] = (home, keyring)

    @classmethod
    def tearDownClass(cls):
        for home, _ in cls.keys.values():
            subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], stderr=subprocess.DEVNULL)
        shutil.rmtree(cls.scratch, ignore_errors=True)

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(dir=self.scratch))
        self.keyring = self.keys["release"][1]
        self.addCleanup(setattr, tsunami_release, "KEYRING", tsunami_release.KEYRING)
        tsunami_release.KEYRING = self.keyring

    def build(self, number, signer="release", machine=None, folder=None):
        """A build folder with two small programs and a signed MANIFEST."""
        folder = folder or self.work / f"build-{number}-{signer}"
        folder.mkdir(exist_ok=True)
        hashes = {}
        for program in tsunami_release.PROGRAMS:
            path = folder / program
            path.write_text(f"#!/bin/sh\necho {program} {number}\n")
            path.chmod(0o755)
            hashes[program] = tsunami_release.sha256(path.read_bytes())
        manifest = "".join([f"{tsunami_release.FORMAT}\n", "version 9.9\n", f"build {number}\n",
                            f"commit {'a' * 40}\n", f"machine {machine or platform.machine()}\n",
                            *(f"sha256 {hashes[p]} {p}\n" for p in tsunami_release.PROGRAMS)])
        (folder / "MANIFEST").write_bytes(manifest.encode())
        (folder / "MANIFEST.sig").write_bytes(
            gpg(self.keys[signer][0], "--armor", "--detach-sign", "-o", "-", data=manifest.encode()))
        return folder

    def load(self, folder, **options):
        return load_release(folder, keyring=self.keyring, **options)

    # The build on this machine

    def test_signed_build_loads(self):
        release = self.load(self.build(7))
        self.assertTrue(release.signed)
        self.assertEqual(release.build, 7)
        self.assertRegex(release.name, r"^r7-[0-9a-f]{16}$")

    def test_rebuilt_program_is_refused(self):
        folder = self.build(7)
        (folder / "tsunamid").write_text("#!/bin/sh\necho changed\n")
        with self.assertRaisesRegex(ReleaseError, "rebuilt"):
            self.load(folder)

    def test_edited_manifest_is_refused(self):
        folder = self.build(7)
        (folder / "MANIFEST").write_bytes((folder / "MANIFEST").read_bytes().replace(b"build 7", b"build 70"))
        with self.assertRaisesRegex(ReleaseError, "signature"):
            self.load(folder)

    def test_other_key_is_refused(self):
        with self.assertRaisesRegex(ReleaseError, "signature"):
            self.load(self.build(7, signer="other"))

    def test_unsigned_build_is_refused(self):
        folder = self.build(7)
        (folder / "MANIFEST").unlink()
        (folder / "MANIFEST.sig").unlink()
        with self.assertRaisesRegex(ReleaseError, "not signed"):
            self.load(folder, allow_unsigned=False)
        release = self.load(folder, allow_unsigned=True)     # as the macOS app does, for now
        self.assertFalse(release.signed)
        self.assertRegex(release.name, r"^u-[0-9a-f]{16}$")

    def test_manifest_needs_every_field(self):
        with self.assertRaises(ReleaseError):
            Manifest.parse(b"tsunami-ng-remote 1\nversion 1\nbuild 3\n")

    def test_candidates_newest_first_and_own_first_on_a_tie(self):
        release = self.load(self.build(7))
        other_seven = "r7-" + "0" * 16
        names = [other_seven, release.name, "r12-" + "1" * 16, "r3-" + "2" * 16, "u-" + "3" * 16, "logs"]
        self.assertEqual(candidates(release, names), ["r12-" + "1" * 16, release.name, other_seven])

    # The server: its shell runs here, so these need a Unix shell.

    def session(self, folder):
        """A RemoteSession whose server is a folder here: its shell runs locally with HOME set."""
        home = self.work / "server-home"
        home.mkdir(exist_ok=True)
        bin_dir = self.work / "fake-bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "sftp").write_text(FAKE_SFTP)
        (bin_dir / "sftp").chmod(0o755)
        self.addCleanup(os.environ.__setitem__, "PATH", os.environ["PATH"])
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
        os.environ["FAKE_HOME"] = str(home)
        self.addCleanup(os.environ.pop, "FAKE_HOME", None)
        session = RemoteSession("fake-server", 46224, folder / "tsunamid", folder / "tsunami")
        self.addCleanup(session.temp.cleanup)
        session.ssh = lambda *arguments, subsystem=False: ["env", f"HOME={home}", "sh", "-c", arguments[-1]]
        session.release = lambda cancel: self.load(folder)
        self.home = home
        return session

    def setUp_server(self):
        tsunami_ssh.CHECKED.clear()
        self.addCleanup(tsunami_ssh.CHECKED.clear)

    def builds_on_server(self):
        return sorted(p.name for p in (self.home / ".tsunami-ng").iterdir())

    @unittest.skipIf(os.name == "nt", "runs a Unix shell as the server")
    def test_empty_server_gets_our_build(self):
        self.setUp_server()
        folder = self.build(7)
        release = self.load(folder)
        name = self.session(folder).programs(Event())
        self.assertEqual(name, release.name)
        installed = self.home / ".tsunami-ng" / name
        for program in tsunami_release.PROGRAMS:
            self.assertEqual((installed / program).read_bytes(), (folder / program).read_bytes())
            self.assertEqual(stat.S_IMODE((installed / program).stat().st_mode), 0o700)
        self.assertTrue((installed / "MANIFEST.sig").is_file())

    @unittest.skipIf(os.name == "nt", "runs a Unix shell as the server")
    def test_older_builds_and_hash_named_copies_are_removed(self):
        self.setUp_server()
        server = self.work / "server-home" / ".tsunami-ng"
        server.mkdir(parents=True)
        old = self.load(self.build(5))
        shutil.copytree(old.folder, server / old.name)
        (server / "tsunamid-0123456789abcdef").write_text("old")
        (server / "logs").mkdir()
        (server / "work.abc").mkdir()
        release = self.load(self.build(7))
        self.session(release.folder).programs(Event())
        self.assertEqual(self.builds_on_server(), sorted([release.name, "logs", "work.abc"]))

    @unittest.skipIf(os.name == "nt", "runs a Unix shell as the server")
    def test_newer_signed_build_on_server_is_used(self):
        self.setUp_server()
        newer = self.load(self.build(9))
        server = self.work / "server-home" / ".tsunami-ng"
        server.mkdir(parents=True)
        shutil.copytree(newer.folder, server / newer.name)
        release = self.load(self.build(7))
        self.assertEqual(self.session(release.folder).programs(Event()), newer.name)
        self.assertEqual(self.builds_on_server(), [newer.name])

    @unittest.skipIf(os.name == "nt", "runs a Unix shell as the server")
    def test_newer_build_signed_by_another_key_is_replaced(self):
        self.setUp_server()
        server = self.work / "server-home" / ".tsunami-ng"
        server.mkdir(parents=True)
        folder = self.build(9, signer="other")
        data = (folder / "MANIFEST").read_bytes()
        name = f"r9-{tsunami_release.sha256(data)[:16]}"
        shutil.copytree(folder, server / name)
        release = self.load(self.build(7))
        self.assertEqual(self.session(release.folder).programs(Event()), release.name)
        self.assertEqual(self.builds_on_server(), [release.name])

    @unittest.skipIf(os.name == "nt", "runs a Unix shell as the server")
    def test_newer_build_for_another_machine_is_not_used(self):
        self.setUp_server()
        foreign = self.build(9, machine="sparc64")
        # Loaded only to name it; the machine is checked on the server's side.
        foreign_name = f"r9-{tsunami_release.sha256((foreign / 'MANIFEST').read_bytes())[:16]}"
        server = self.work / "server-home" / ".tsunami-ng"
        server.mkdir(parents=True)
        shutil.copytree(foreign, server / foreign_name)
        release = self.load(self.build(7))
        self.assertEqual(self.session(release.folder).programs(Event()), release.name)

    @unittest.skipIf(os.name == "nt", "runs a Unix shell as the server")
    def test_damaged_copy_is_uploaded_again(self):
        self.setUp_server()
        release = self.load(self.build(7))
        name = self.session(release.folder).programs(Event())
        tsunamid = self.home / ".tsunami-ng" / name / "tsunamid"
        tsunamid.write_text("#!/bin/sh\necho damaged\n")
        tsunami_ssh.CHECKED.clear()         # a new connection, as from another start of the app
        self.assertEqual(self.session(release.folder).programs(Event()), name)
        self.assertEqual(tsunamid.read_bytes(), (release.folder / "tsunamid").read_bytes())

    @unittest.skipIf(os.name == "nt", "runs a Unix shell as the server")
    def test_reconnect_only_looks_that_the_build_is_there(self):
        self.setUp_server()
        release = self.load(self.build(7))
        name = self.session(release.folder).programs(Event())
        tsunamid = self.home / ".tsunami-ng" / name / "tsunamid"
        tsunamid.write_text("#!/bin/sh\necho changed\n")     # not hashed again on reconnect
        self.assertEqual(self.session(release.folder).programs(Event()), name)
        self.assertIn(b"changed", tsunamid.read_bytes())
        tsunamid.unlink()                                     # but a missing one is noticed
        self.assertEqual(self.session(release.folder).programs(Event()), name)
        self.assertEqual(tsunamid.read_bytes(), (release.folder / "tsunamid").read_bytes())

    @unittest.skipIf(os.name == "nt", "runs a Unix shell as the server")
    def test_text_from_shell_startup_files_is_ignored(self):
        """A server whose ~/.bashrc prints on every command, as some do."""
        self.setUp_server()
        release = self.load(self.build(7))
        session = self.session(release.folder)
        run = session.ssh
        session.ssh = lambda *arguments, subsystem=False: run(
            "echo 'Welcome to plex server'; echo yes; echo tsunami 1234; " + arguments[-1])
        self.assertEqual(session.programs(Event()), release.name)
        program = release.folder / "tsunami"
        self.assertEqual(session.checksums([program, release.folder / "missing"], Event()),
                         [tsunami_release.sha256(program.read_bytes()), None])


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(shutil.which("bash") and os.name != "nt", "needs bash on a Unix (on Windows, bash is WSL's)")
class LoginShell(unittest.TestCase):
    """The server's SSH runs each command with the account's login shell; the scripts are for sh."""

    def test_scripts_run_with_sh_whatever_the_login_shell(self):
        from tsunami_ssh import LIST_BUILDS, posix_shell
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".tsunami-ng").mkdir()
            # bash with failglob stops at a pattern nothing matches, as zsh does by default.
            login_shell = ["env", f"HOME={home}", "bash", "-O", "failglob", "-c"]
            plain = subprocess.run([*login_shell, LIST_BUILDS], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertIn(b"no match", plain.stderr)
            wrapped = subprocess.run([*login_shell, posix_shell(LIST_BUILDS)], stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
            self.assertEqual((wrapped.returncode, wrapped.stderr), (0, b""))

    def test_quoting_survives(self):
        from tsunami_ssh import posix_shell
        script = """printf '%s|' "it's" 'a "b"' \\\\ "$((1 + 2))"; echo"""
        output = subprocess.run(["bash", "-c", posix_shell(script)], stdout=subprocess.PIPE).stdout
        self.assertEqual(output, subprocess.run(["sh", "-c", script], stdout=subprocess.PIPE).stdout)
