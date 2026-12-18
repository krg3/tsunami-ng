"""Tests of listing folders: the SFTP session kept open for a connection, the order of the
desktop file lists and their find as you type: python3 -m unittest discover -s tests"""
from pathlib import Path
import shutil
import sys
import tempfile
from threading import Event
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tsunami_desktop import find_rows, find_status, next_found, sorted_listing
from tsunami_manager import FileEntry
from tsunami_sftp import DirectoryReader, SftpSession, list_directory

SFTP_SERVER = next((path for path in ("/usr/lib/openssh/sftp-server", "/usr/libexec/openssh/sftp-server",
                                      "/usr/lib/ssh/sftp-server", "/usr/libexec/sftp-server")
                    if Path(path).is_file()), None)


@unittest.skipUnless(SFTP_SERVER, "needs OpenSSH's sftp-server")
class Session(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="tsunami-listing-test-"))
        self.addCleanup(shutil.rmtree, self.folder)
        # More names than the reads kept in flight bring, so the listing takes several rounds.
        self.count = DirectoryReader.READ_AHEAD * 100 * 2 + 37
        for number in range(self.count):
            (self.folder / f"d{number}").mkdir()
        (self.folder / "file.txt").write_bytes(b"12345")
        self.session = SftpSession([SFTP_SERVER])
        self.addCleanup(self.session.close)

    def test_long_listing_through_one_session(self):
        for _ in range(3):
            path, entries = list_directory(None, str(self.folder), Event(), session=self.session)
            self.assertEqual(path, str(self.folder.resolve()))
            self.assertEqual(len(entries), self.count + 1)
            self.assertEqual(len({name for name, *_ in entries}), self.count + 1)
            self.assertIn(("file.txt", 5, False), [entry[:3] for entry in entries])
        process = self.session.process
        list_directory(None, str(self.folder), Event(), session=self.session)
        self.assertIs(self.session.process, process)        # the same session each time

    def test_recovers_after_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "SFTP"):
            list_directory(None, str(self.folder / "missing"), Event(), session=self.session)
        _, entries = list_directory(None, str(self.folder), Event(), session=self.session)
        self.assertEqual(len(entries), self.count + 1)

    def test_starts_again_when_the_session_ended(self):
        list_directory(None, str(self.folder), Event(), session=self.session)
        self.session.process.kill()
        self.session.process.wait()
        _, entries = list_directory(None, str(self.folder), Event(), session=self.session)
        self.assertEqual(len(entries), self.count + 1)

    def test_cancelled(self):
        cancel = Event()
        cancel.set()
        with self.assertRaisesRegex(RuntimeError, "Cancelled"):
            list_directory(None, str(self.folder), cancel, session=self.session)

    def test_same_as_a_session_of_its_own(self):
        _, kept = list_directory(None, str(self.folder), Event(), session=self.session)
        _, own = list_directory([SFTP_SERVER], str(self.folder), Event())
        self.assertEqual(sorted(kept), sorted(own))


def entry(name, directory=False, size=0, modified=None):
    return FileEntry(name, size, directory, modified)


class Order(unittest.TestCase):
    entries = [entry("b.txt", size=5, modified=3), entry("A", True, 4096, 9), entry(".."),
               entry("c.txt", size=1, modified=1), entry("a.txt", size=5, modified=2), entry("Z", True, 4096, 1)]

    def names(self, *arguments, folders_first=True):
        return [item.name for item in sorted_listing(self.entries, folders_first, *arguments)]

    def test_own_order(self):
        self.assertEqual(self.names(), ["..", "A", "Z", "a.txt", "b.txt", "c.txt"])

    def test_by_column_either_way_keeps_parent_and_folders_on_top(self):
        self.assertEqual(self.names("size"), ["..", "A", "Z", "c.txt", "a.txt", "b.txt"])
        self.assertEqual(self.names("size", True), ["..", "Z", "A", "b.txt", "a.txt", "c.txt"])
        self.assertEqual(self.names("modified", True), ["..", "A", "Z", "b.txt", "a.txt", "c.txt"])
        self.assertEqual(self.names("name", True, folders_first=False),
                         ["..", "Z", "c.txt", "b.txt", "a.txt", "A"])


class Find(unittest.TestCase):
    names = ["..", "prepare.txt", "Report.txt", "reports", "other", "report-2.txt"]

    def test_prefers_names_starting_with_the_text(self):
        found, row = find_rows(self.names, "REP")
        self.assertEqual(found, [1, 2, 3, 5])
        self.assertEqual(row, 2)
        self.assertEqual(find_status(found, row), "2 of 4")

    def test_falls_back_to_names_holding_it(self):
        self.assertEqual(find_rows(self.names, "pare"), ([1], 1))
        self.assertEqual(find_rows(self.names, ".."), ([], None))     # never the parent row
        self.assertEqual(find_rows(self.names, "zzz"), ([], None))
        self.assertEqual(find_status([], None), "No match")
        self.assertEqual(find_rows(self.names, ""), ([], None))

    def test_next_and_previous_go_round(self):
        found = [1, 2, 3, 5]
        self.assertEqual(next_found(found, 3, 1), 5)
        self.assertEqual(next_found(found, 5, 1), 1)
        self.assertEqual(next_found(found, 1, -1), 5)
        self.assertEqual(next_found(found, 4, -1), 3)
        self.assertEqual(next_found(found, -1, 1), 1)
        self.assertIsNone(next_found([], 0, 1))


if __name__ == "__main__":
    unittest.main()
