"""Resuming Tsunami transfers that stopped partway.

While a file arrives, the receiving client syncs it to disk every couple of seconds and
reports how much of it, from the start, is safely written. That much is kept when the
transfer fails, is cancelled or the program closes, in a partial file beside the
destination (".NAME.tsunami-ng-part"), and recorded here. Queuing or retrying the same
file from the same server later asks the sender to carry on after the kept part.

A kept part is used only when it still matches: the same size of source, a partial file at
least that long, and for uploads the same modification time of the local file. For
downloads, where the source is on the server, samples of the kept part are compared with
the server's file instead. Turn on Verify to check every resumed file in full.
"""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import threading
import time

MIN_RESUME = 8 << 20        # less than this is quicker to send again than to check
SAMPLE = 1 << 20            # bytes in each sample compared before a download resumes
EXPIRE = 30 * 24 * 3600     # kept parts not resumed within this many seconds are forgotten


def partial_name(path):
    """The partial file beside a destination path, local or remote."""
    return path.parent / f".{path.name}.tsunami-ng-part"


def resume_key(session, job):
    port = next((option.split("=", 1)[1] for option in getattr(session, "ssh_options", ())
                 if option.startswith("Port=")), "")
    return "\0".join((job.direction, f"{session.target}:{port}", job.remote, str(job.local)))


def sample_offsets(saved):
    """Where to sample a kept part: its start, middle and end, aligned to 64 KiB."""
    if saved < SAMPLE:
        return []
    last = (saved - SAMPLE) // 65536 * 65536
    return sorted({0, last // 2 // 65536 * 65536, last})


def local_samples(path, offsets):
    digests = []
    with open(path, "rb") as stream:
        for offset in offsets:
            stream.seek(offset)
            digests.append(hashlib.sha256(stream.read(SAMPLE)).hexdigest())
    return digests


class ResumeStore:
    """Kept parts of stopped transfers, saved as JSON so they survive a restart."""

    def __init__(self, path):
        self.path, self.lock = Path(path), threading.Lock()
        self.records = {}
        try:
            loaded = json.loads(self.path.read_text())
        except (OSError, ValueError):
            loaded = {}
        now = time.time()
        for key, record in loaded.items() if isinstance(loaded, dict) else ():
            if not isinstance(record, dict) or now - record.get("updated", 0) > EXPIRE:
                if isinstance(record, dict) and key.startswith("Get\0"):
                    self.discard_local(record)
                continue
            self.records[key] = record

    @staticmethod
    def discard_local(record):
        try:
            os.unlink(record["partial"])
        except (OSError, KeyError, TypeError):
            pass

    def get(self, key):
        with self.lock:
            record = self.records.get(key)
            return dict(record) if record else None

    def save(self, key, **record):
        with self.lock:
            self.records[key] = {**self.records.get(key, {}), **record, "updated": time.time()}
            self.write()

    def drop(self, key):
        with self.lock:
            if self.records.pop(key, None) is not None:
                self.write()

    def write(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.records))
            os.replace(temporary, self.path)
        except OSError:
            pass    # resuming is a convenience; a transfer never fails for it


def remote_partial(job):
    return str(partial_name(PurePosixPath(job.remote)))
