"""Tests of the platform helpers: python3 -m unittest discover -s tests"""
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tsunami_platform import WINDOWS, private_folder


class PrivateFolder(unittest.TestCase):
    def test_made_with_parents_and_usable(self):
        with tempfile.TemporaryDirectory() as scratch:
            folder = Path(scratch) / "a" / "b"
            private_folder(folder)
            private_folder(folder)          # already there: fine
            (folder / "file").write_text("x")
            self.assertEqual((folder / "file").read_text(), "x")
            if not WINDOWS:
                self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)

    @unittest.skipUnless(WINDOWS, "Windows permissions")
    def test_windows_folder_inherits_its_parents_permissions(self):
        import subprocess
        with tempfile.TemporaryDirectory() as scratch:
            folder = Path(scratch) / "private"
            private_folder(folder)
            listing = subprocess.run(["icacls", str(folder)], stdout=subprocess.PIPE, text=True).stdout
            entries = [line for line in listing.splitlines() if ":(" in line]
            self.assertTrue(entries)
            for line in entries:                    # each inherited, none of its own
                self.assertIn(":(I)", line)


if __name__ == "__main__":
    unittest.main()
