"""What differs between Unix (Linux, macOS) and Windows for the rest of the app: files that a
child process writes while this one reads them, waiting for output on pipes, stopping a child
with its own children, and locking files. On Unix each is the call the app always made."""
import os
import subprocess
import tempfile
import threading
import time

WINDOWS = os.name == "nt"

# Where the SSH session keeps its control socket and other private files. On Unix a short
# path, as socket paths are limited in length; on Windows the user's own temporary folder.
TEMP_ROOT = None if WINDOWS else "/tmp"


class Capture:
    """Windows' stand-in for tempfile.TemporaryFile as the output file of a child process.

    A child given a handle shares its file position with this process, so reading at an
    offset here would move where the child writes. The child gets a handle of its own (as
    fileno()); this process reads through another, opened separately, with its own position."""

    def __init__(self):
        fd, self.path = tempfile.mkstemp(prefix="tsunami-ng-")
        self.writer = os.fdopen(fd, "w+b")
        self.reader = open(self.path, "rb")
        self.lock = threading.Lock()

    def fileno(self):
        return self.writer.fileno()

    def write(self, data):
        self.writer.write(data)
        self.writer.flush()
        return len(data)

    def flush(self):
        self.writer.flush()

    def seek(self, offset, whence=0):
        return self.reader.seek(offset, whence)

    def read(self, size=-1):
        return self.reader.read(size)

    def pread(self, size, offset):
        with self.lock:
            self.reader.seek(offset)
            return self.reader.read(size)

    def close(self):
        for stream in (self.reader, self.writer):
            try:
                stream.close()
            except OSError:
                pass
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def capture():
    """A temporary file for a child process's output, which may be read while it runs."""
    return Capture() if WINDOWS else tempfile.TemporaryFile()


def pread(stream, size, offset):
    """Read size bytes at offset of a file, without moving its position for others."""
    if hasattr(stream, "pread"):
        return stream.pread(size, offset)
    if hasattr(os, "pread"):
        return os.pread(stream.fileno(), size, offset)
    # Windows, a file no child shares: move to offset and back.
    fd = stream.fileno()
    position = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, size)
    finally:
        os.lseek(fd, position, os.SEEK_SET)


if WINDOWS:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _peek = ctypes.windll.kernel32.PeekNamedPipe
    _peek.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                      ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _peek.restype = wintypes.BOOL

    def _pipe_ready(stream):
        """Data waiting on a pipe, or its other end closed (a read then returns b"")."""
        available = wintypes.DWORD()
        if not _peek(msvcrt.get_osfhandle(stream.fileno()), None, 0, None, ctypes.byref(available), None):
            return True
        return available.value > 0


def wait_readable(streams, timeout):
    """The pipes among streams with data to read (or at their end), waiting at most timeout
    seconds; [] if none. A read of os.read(stream.fileno(), n) then does not block."""
    if not WINDOWS:
        import selectors
        with selectors.DefaultSelector() as selector:
            for stream in streams:
                selector.register(stream, selectors.EVENT_READ)
            return [key.fileobj for key, _ in selector.select(timeout)]
    deadline = time.monotonic() + timeout
    while True:
        ready = [stream for stream in streams if _pipe_ready(stream)]
        if ready or time.monotonic() >= deadline:
            return ready
        time.sleep(0.01)


def new_group():
    """Popen options to start a child in a group of its own, which stop_group stops whole."""
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def stop_group(process):
    """Ask a child started with new_group(), and on Unix its own children, to stop."""
    try:
        if WINDOWS:
            process.terminate()
        else:
            import signal
            os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def private_folder(path):
    """Make a folder (and any missing parents) only this user may use. On Windows, as any
    folder: those in the user's own folder are private already, by the permissions they
    inherit from it. Python 3.13 and later give a folder made with mode 0o700 permissions of
    its own instead, for SYSTEM, Administrators and the folder's owner alone; and the owner of
    a folder made by a program run as administrator (as the installer can start the app) is
    the Administrators group, not the user, who then cannot use it."""
    path.mkdir(parents=True, exist_ok=True, **({} if WINDOWS else {"mode": 0o700}))


def lock(stream, wait=True):
    """Lock an open file for this process until it is closed. Without wait, raise OSError
    if another process holds the lock."""
    if WINDOWS:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)


def shell_icon(suffix, directory, large, convert):
    """convert(handle) for the icon Windows' shell shows for files with this suffix (".mkv"), or
    for a folder; None if there is none. Goes by the name alone: the file need not exist here."""
    if not WINDOWS:
        return None
    import ctypes
    from ctypes import wintypes

    class FileInfo(ctypes.Structure):
        _fields_ = [("icon", wintypes.HANDLE), ("index", ctypes.c_int), ("attributes", wintypes.DWORD),
                    ("display_name", wintypes.WCHAR * 260), ("type_name", wintypes.WCHAR * 80)]

    get_info = ctypes.WinDLL("shell32").SHGetFileInfoW
    get_info.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.UINT, wintypes.UINT]
    get_info.restype = ctypes.c_size_t
    destroy = ctypes.WinDLL("user32").DestroyIcon
    destroy.argtypes = [wintypes.HANDLE]
    info = FileInfo()
    # SHGFI_ICON | SHGFI_USEFILEATTRIBUTES, and SHGFI_SMALLICON unless large
    flags = 0x100 | 0x10 | (0 if large else 0x1)
    attributes = 0x10 if directory else 0x80    # FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_NORMAL
    if not get_info("name" + suffix, attributes, ctypes.byref(info), ctypes.sizeof(info), flags) or not info.icon:
        return None
    try:
        return convert(info.icon)
    finally:
        destroy(info.icon)
