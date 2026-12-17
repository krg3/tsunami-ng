"""Finding new files in watched folders for tsunami-ng-watch.

On filesystems that report changes, the watchdog package says when something happened, so an
idle watcher does next to nothing. Elsewhere, such as network shares, where changes made by
other machines are never reported, the folder is read every few seconds instead. Either way a
file is handed over only once its size and date have stayed the same for a while.
"""
from fnmatch import fnmatch
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import threading
import time

try:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer
except ImportError:
    FileSystemEventHandler, Observer = object, None

# Filesystems whose changes all pass through this machine's kernel. Anything not listed (NFS,
# SMB, sshfs and other FUSE mounts, shared folders of virtual machines) is read instead.
LOCAL_FILESYSTEMS = {
    "linux": {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "bcachefs", "jfs", "reiserfs", "nilfs2",
              "tmpfs", "ramfs", "overlay", "vfat", "msdos", "exfat", "ntfs", "ntfs3", "fuseblk", "hfs", "hfsplus"},
    "darwin": {"apfs", "hfs", "exfat", "msdos", "ntfs"},
}
FULL_SCAN = 600         # with events, the folder is still read this often, in case one was missed
CHECK_FOLDER = 30       # how often to look whether the folder is (still) there
EMPTY_SETTLE = 60       # empty files are often placeholders that get their contents later
PARTIAL_SUFFIXES = (".part", ".partial", ".crdownload", ".download", ".filepart", ".aria2", ".tmp")
DEFAULT_IGNORE = tuple("*" + suffix for suffix in PARTIAL_SUFFIXES) + ("~$*", "*.swp", "Thumbs.db", "desktop.ini")


def signature(path):
    """What tells one version of a file from another: (size, mtime_ns). None if it is not a regular file."""
    try:
        info = os.lstat(path)
    except (OSError, ValueError):
        return None
    return (info.st_size, info.st_mtime_ns) if stat.S_ISREG(info.st_mode) else None


def linux_filesystem(path, mounts):
    """The filesystem type of path, from the text of /proc/self/mountinfo."""
    best, kind = -1, ""
    for line in mounts.splitlines():
        before, _, after = line.partition(" - ")
        fields = before.split(" ")
        if len(fields) < 5 or not after:
            continue
        point = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), fields[4])
        if (path == point or path.startswith(point.rstrip("/") + "/")) and len(point) >= best:
            best, kind = len(point), after.split(" ")[0]    # a later mount on the same place hides the earlier
    return kind


def mac_filesystem(device_listing, mounts):
    """The filesystem type from the output of df -P and mount; "remote" for one that is not local."""
    fields = device_listing.splitlines()[-1].split(None, 5) if device_listing.strip() else []
    if len(fields) < 6:
        return ""
    for line in mounts.splitlines():
        match = re.match(r"(.+) on (.+) \(([^()]*)\)$", line)
        if match and match.group(2) == fields[5]:
            options = [option.strip() for option in match.group(3).split(",")]
            return options[0] if "local" in options else "remote"
    return ""


def filesystem(path):
    path = os.path.realpath(path)
    try:
        if sys.platform == "darwin":
            listing = subprocess.run(["/bin/df", "-P", path], capture_output=True, timeout=10).stdout
            mounts = subprocess.run(["/sbin/mount"], capture_output=True, timeout=10).stdout
            return mac_filesystem(os.fsdecode(listing), os.fsdecode(mounts))
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as stream:
            return linux_filesystem(path, stream.read())
    except (OSError, subprocess.TimeoutExpired):
        return ""


def reports_changes(kind):
    return kind in LOCAL_FILESYSTEMS.get("darwin" if sys.platform == "darwin" else "linux", ())


class Handler(FileSystemEventHandler):
    """Passes on the paths of events that can mean a new or changed file. Reading a file makes
    events too (opened, closed without writing); those are left out, as sending one causes them."""

    def __init__(self, touched):
        super().__init__()
        self.touched = touched

    def on_any_event(self, event):
        if event.event_type in ("created", "closed") or (event.event_type == "modified" and not event.is_directory):
            self.touched(event.src_path)
        elif event.event_type == "moved":
            self.touched(event.dest_path)


class Folder:
    """One watched folder. poll() returns files that are ready to send, as (name, path, signature)
    with name relative to the folder. skip(name, signature) says which are already dealt with."""

    def __init__(self, path, log, wake, skip, *, settle=10, interval=5, method="auto", recursive=True,
                 hidden=False, ignore=DEFAULT_IGNORE):
        self.path, self.log, self.wake, self.skip = Path(path), log, wake, skip
        self.settle, self.interval, self.method = settle, interval, method
        self.recursive, self.hidden, self.ignore = recursive, hidden, tuple(ignore)
        self.root = None            # the folder with links resolved, while it is there
        self.identity = None
        self.observer = None
        self.lock, self.changed = threading.Lock(), set()
        self.candidates = {}        # name -> (signature, when to look again)
        self.present = None         # every file name in the last full scan
        self.check_at = self.scan_at = 0.0
        self.missing = self.failing = False
        self.unreadable = set()

    # -- The folder itself

    def choose_method(self):
        """(whether to use events, why)"""
        kind = filesystem(self.path)
        if self.method == "scan":
            return False, "as configured"
        if Observer is None:
            return False, "the Python package watchdog is not installed"
        if self.method == "events":
            return True, "as configured"
        if reports_changes(kind):
            return True, f"{kind} reports changes"
        return False, f"{kind or 'this filesystem'} does not report every change"

    def attach(self, now):
        """Find the folder, or notice that it went away or was replaced, as when a share is mounted."""
        self.check_at = now + CHECK_FOLDER
        try:
            info = os.stat(self.path)
            identity = (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None
        except OSError:
            identity = None
        if identity is None:
            if not self.missing:
                self.log(f"{self.path} is not there; looking again every {CHECK_FOLDER} seconds")
            self.missing = True
            self.detach()
            return
        if identity == self.identity and (self.observer is None or self.observer.is_alive()):
            return
        self.detach()
        self.missing, self.identity = False, identity
        self.root = os.path.realpath(self.path)
        events, reason = self.choose_method()
        if events:
            observer = Observer()
            try:
                observer.schedule(Handler(self.touched), self.root, recursive=self.recursive)
                observer.start()
                self.observer = observer
            except (OSError, RuntimeError) as error:    # such as Linux's limit on inotify watches
                reason = f"could not watch for changes: {error}"
        if not self.failing:
            self.log(f"Watching {self.path} for changes ({reason})" if self.observer
                     else f"Reading {self.path} every {self.interval:g} seconds ({reason})")
        self.scan_at = now

    def detach(self):
        observer, self.observer = self.observer, None
        self.root = self.identity = self.present = None
        self.candidates.clear()
        if observer:
            observer.stop()
            observer.join(5)

    def touched(self, path):
        """Called from watchdog's thread."""
        with self.lock:
            self.changed.add(os.fsdecode(path))
        self.wake()

    # -- Files in it

    def wanted(self, name):
        parts = name.split("/")
        if len(parts) > 1 and not self.recursive:
            return False
        for part in parts:
            if part.startswith(".tsunami-ng-") or part.endswith(".tsunami-ng-part"):
                return False
            if part.startswith(".") and not self.hidden:
                return False
            if any(fnmatch(part, pattern) for pattern in self.ignore):
                return False
        return True

    def walk(self, start=""):
        """Yield (name, signature) of the regular files under start. Links are not followed."""
        waiting = [start]
        while waiting:
            relative = waiting.pop()
            try:
                with os.scandir(os.path.join(self.root, relative)) as contents:
                    items = list(contents)
                self.unreadable.discard(relative)
            except OSError as error:
                if relative == start:
                    raise
                if relative not in self.unreadable:
                    self.unreadable.add(relative)
                    self.log(f"Could not read {os.path.join(self.root, relative)}: {error.strerror or error}")
                continue
            for item in items:
                name = f"{relative}/{item.name}" if relative else item.name
                if not self.wanted(name):
                    continue
                try:
                    if item.is_dir(follow_symlinks=False):
                        if self.recursive:
                            waiting.append(name)
                    elif item.is_file(follow_symlinks=False):
                        info = item.stat(follow_symlinks=False)
                        yield name, (info.st_size, info.st_mtime_ns)
                except OSError:
                    continue    # gone again

    def consider(self, name, found, now):
        if name not in self.candidates and found and self.wanted(name) and not self.skip(name, found):
            self.candidates[name] = (found, now + self.patience(found))

    def patience(self, found):
        return self.settle if found[0] else max(self.settle, EMPTY_SETTLE)

    def recheck(self, name):
        """Look at a file again, as one may have been replaced while the last version was sent."""
        if self.root:
            self.consider(name, signature(os.path.join(self.root, name)), time.monotonic())

    def look_at_changes(self, now):
        with self.lock:
            changed, self.changed = self.changed, set()
        for path in changed:
            relative = os.path.relpath(path, self.root)
            if relative == "." or relative.startswith(".."):
                # Reported under another spelling of the folder's path.
                self.scan_at = now
            elif os.path.isdir(path) and not os.path.islink(path):
                if self.recursive and self.wanted(relative):
                    try:
                        for name, found in self.walk(relative):
                            self.consider(name, found, now)
                    except OSError:
                        pass    # gone again
            else:
                self.consider(relative, signature(path), now)

    def scan(self, now):
        started = time.monotonic()
        present = set()
        try:
            for name, found in self.walk():
                present.add(name)
                self.consider(name, found, now)
        except OSError as error:
            if not self.failing:
                self.log(f"Could not read {self.path}: {error.strerror or error}")
            self.failing = True
            self.check_at, self.identity = now + CHECK_FOLDER, None
            self.scan_at = now + CHECK_FOLDER
            return
        self.present, self.failing = present, False
        taken = time.monotonic() - started
        # A large tree on a slow share is read less often, so it is not read all the time.
        self.scan_at = now + taken + max(FULL_SCAN if self.observer else self.interval, 10 * taken)

    def in_progress(self, name):
        """Whether a partial file beside name says that its contents are still arriving."""
        path = os.path.join(self.root, name)
        return any(os.path.lexists(path + suffix) for suffix in PARTIAL_SUFFIXES)

    def poll(self, now):
        if now >= self.check_at:
            self.attach(now)
        if self.root is None:
            return []
        self.look_at_changes(now)
        if now >= self.scan_at:
            self.scan(now)
        ready = []
        for name, (found, due) in list(self.candidates.items()):
            if now < due:
                continue
            path = os.path.join(self.root, name)
            current = signature(path)
            if current is None or self.skip(name, current):
                del self.candidates[name]
            elif current != found or self.in_progress(name):
                self.candidates[name] = (current, now + self.patience(current))
            else:
                del self.candidates[name]
                ready.append((name, Path(path), current))
        return ready

    def due(self, now):
        """Seconds until poll() has something to do, if nothing changes before."""
        times = [self.check_at] + ([self.scan_at] if self.root else [])
        times += [due for _, due in self.candidates.values()]
        return max(0.0, min(times) - now)
