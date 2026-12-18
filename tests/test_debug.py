"""Tests of the debug log: python3 -m unittest discover -s tests"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent

PROGRAM = """
import subprocess, sys, threading
import tsunami_debug
from tsunami_ssh import run_client
from threading import Event
tsunami_debug.setup("test")
try:
    run_client([sys.executable, "-c", "import sys; print('said this'); sys.exit('and failed')"], Event())
except RuntimeError:
    tsunami_debug.log.info("caught it", exc_info=True)
subprocess.run([sys.executable, "-c", "import os; print(os.environ.get('TSUNAMI_NG_DEBUG'))"])
thread = threading.Thread(target=lambda: 1 / 0, name="worker")
thread.start()
thread.join()
raise ValueError("nobody caught this")
"""


class DebugLog(unittest.TestCase):
    def run_program(self, value):
        environment = {**os.environ, "PYTHONPATH": str(ROOT)}
        environment.pop("TSUNAMI_NG_DEBUG", None)
        if value is not None:
            environment["TSUNAMI_NG_DEBUG"] = value
        return subprocess.run([sys.executable, "-c", PROGRAM], env=environment, cwd=ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_records_commands_and_errors(self):
        with tempfile.TemporaryDirectory() as scratch:
            file = Path(scratch) / "debug.log"
            result = self.run_program(str(file))
            text = file.read_text(encoding="utf-8")
        self.assertRegex(text, r"\[\d+ test\] tsunami-ng INFO: Started test")
        self.assertRegex(text, r"Started pid \d+: .*print\('said this'\)")
        self.assertRegex(text, r"ended with status 1\n  output: said this\n  errors: and failed")
        self.assertIn("caught it\nTraceback", text)
        self.assertIn("Uncaught error in thread worker", text)
        self.assertIn("ZeroDivisionError", text)
        self.assertIn("Uncaught error", text)
        self.assertIn("ValueError: nobody caught this", text)
        # The programs started from here are told where the log is; the error still reaches stderr.
        self.assertIn(str(file.resolve()), result.stdout)
        self.assertIn("nobody caught this", result.stderr)

    def test_off_unless_asked(self):
        with tempfile.TemporaryDirectory() as scratch:
            environment_home = {"HOME": scratch, "USERPROFILE": scratch}
            result = subprocess.run([sys.executable, "-c", "import tsunami_debug; print(tsunami_debug.setup())"],
                                    env={**os.environ, **environment_home, "PYTHONPATH": str(ROOT),
                                         "TSUNAMI_NG_DEBUG": "0"},
                                    stdout=subprocess.PIPE, text=True)
            self.assertEqual(result.stdout.strip(), "None")
            self.assertFalse((Path(scratch) / ".config" / "tsunami-ng" / "debug.log").exists())


if __name__ == "__main__":
    unittest.main()
