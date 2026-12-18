"""The debug log: a file for sorting out problems, off unless asked for.

Turn it on with --debug (or --debug=FILE), or with TSUNAMI_NG_DEBUG=1 (or =FILE) in the
environment. The file is ~/.config/tsunami-ng/debug.log unless one is named. Every process of
the app writes to it: the app sets TSUNAMI_NG_DEBUG to the file, so the programs it starts
(on Windows the app's own ssh and sftp, and the SSH login they keep open) find it too. Each
line names its process.

It records what the app logs, with the traceback of the error when there is one; each
command the app runs, with its exit status and, when it fails, its error output; errors no
one caught; and Paramiko's log of SSH logins. Passwords and the transfer passphrases do not
appear in it: they travel on standard input or in the environment, neither of which is logged.
"""
import logging
import os
from pathlib import Path
import platform
import subprocess
import sys
import threading

from tsunami_platform import private_folder

ENV = "TSUNAMI_NG_DEBUG"
LIMIT = 4000        # characters kept of a command line or of a command's output

log = logging.getLogger("tsunami-ng")
_path = None


def default_path():
    return Path.home() / ".config" / "tsunami-ng" / "debug.log"


def path():
    """The debug log in use by this process, or None when it is off."""
    return _path


def enable(file=None, role=None):
    """Turn the debug log on for this process and the programs it starts."""
    os.environ[ENV] = str(Path(file).expanduser().resolve()) if file and file != "1" else "1"
    return setup(role)


def setup(role=None):
    """Start the debug log if TSUNAMI_NG_DEBUG asks for one. Safe to call more than once."""
    global _path
    value = os.environ.get(ENV, "").strip()
    if _path or not value or value == "0":
        return _path
    file = default_path() if value == "1" else Path(value).expanduser()
    try:
        private_folder(file.parent)
        handler = logging.FileHandler(file, mode="a", encoding="utf-8", errors="backslashreplace")
    except OSError as error:
        print(f"Cannot write the debug log {file}: {error}", file=sys.stderr or sys.__stderr__)
        return None
    _path = file.resolve()
    os.environ[ENV] = str(_path)            # the programs started from here use the same file
    role = role or Path(sys.argv[0]).name
    handler.setFormatter(logging.Formatter(
        f"%(asctime)s.%(msecs)03d [{os.getpid()} {role}] %(name)s %(levelname)s: %(message)s",
        "%Y-%m-%d %H:%M:%S"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    _watch_errors()
    _watch_commands()
    log.info("Started %s: %s", role, shorten(subprocess.list2cmdline(sys.argv) if os.name == "nt"
                                              else " ".join(sys.argv)))
    log.info("Python %s on %s (%s)%s", platform.python_version(), platform.platform(),
             platform.machine(), ", frozen" if getattr(sys, "frozen", False) else "")
    return _path


def shorten(text, limit=LIMIT):
    text = str(text)
    return text if len(text) <= limit else f"{text[:limit]}... ({len(text) - limit} more characters)"


def output(data):
    """A command's output as text for the log."""
    if isinstance(data, (bytes, bytearray)):
        data = bytes(data).decode("utf-8", "backslashreplace")
    return shorten((data or "").strip()) or "(none)"


def _describe(args):
    if isinstance(args, (str, bytes)):
        return os.fsdecode(args)
    words = [os.fsdecode(word) if isinstance(word, bytes) else str(word) for word in args]
    return subprocess.list2cmdline(words) if os.name == "nt" else " ".join(words)


def _watch_errors():
    """Errors no one caught, which a windowed app would otherwise lose without a word."""
    previous = sys.excepthook

    def excepthook(kind, value, traceback):
        log.critical("Uncaught error", exc_info=(kind, value, traceback))
        try:
            previous(kind, value, traceback)
        except Exception:
            pass
    sys.excepthook = excepthook
    previous_thread = threading.excepthook

    def thread_excepthook(arguments):
        if arguments.exc_type is not SystemExit:
            name = arguments.thread.name if arguments.thread else "?"
            log.critical("Uncaught error in thread %s", name,
                         exc_info=(arguments.exc_type, arguments.exc_value, arguments.exc_traceback))
        previous_thread(arguments)
    threading.excepthook = thread_excepthook


def _watch_commands():
    """Each command started, and its exit status once something waits for it."""
    popen = subprocess.Popen
    start, wait, poll = popen.__init__, popen.wait, popen.poll

    def __init__(self, args, *more, **options):
        try:
            start(self, args, *more, **options)
        except Exception as error:
            log.debug("Could not start %s: %s", shorten(_describe(args)), error)
            raise
        self._tsunami_debug_reported = False
        self._tsunami_debug_command = Path(os.fsdecode(args if isinstance(args, (str, bytes)) else args[0])).name
        log.debug("Started pid %s%s: %s", self.pid,
                  f" in {options['cwd']}" if options.get("cwd") else "", shorten(_describe(args)))

    def ended(self):
        if self.returncode is not None and getattr(self, "_tsunami_debug_reported", True) is False:
            self._tsunami_debug_reported = True
            log.debug("pid %s (%s) exited with status %s", self.pid, self._tsunami_debug_command, self.returncode)

    def patched_wait(self, timeout=None):
        try:
            return wait(self, timeout)
        finally:
            ended(self)

    def patched_poll(self):
        code = poll(self)
        if code is not None:
            ended(self)
        return code

    popen.__init__, popen.wait, popen.poll = __init__, patched_wait, patched_poll
