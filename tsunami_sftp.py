"""Read directories and make simple changes over the SFTP v3 subsystem."""
from dataclasses import dataclass, field
import os
import selectors
import stat
import struct
import subprocess
import tempfile
import time


def uint(value):
    return struct.pack(">I", value)


def string(value):
    return uint(len(value)) + value


class Packet:
    def __init__(self, data):
        self.data = memoryview(data)
        self.offset = 0

    def take(self, length):
        end = self.offset + length
        if end > len(self.data):
            raise ValueError("Truncated SFTP packet")
        result = self.data[self.offset:end]
        self.offset = end
        return result

    def number(self, length=4):
        return int.from_bytes(self.take(length), "big")

    def string(self):
        return bytes(self.take(self.number()))

    def attributes(self):
        flags = self.number()
        size = self.number(8) if flags & 1 else 0
        if flags & 2:
            self.take(8)
        permissions = self.number() if flags & 4 else 0
        modified = None
        if flags & 8:
            self.number()           # access time
            modified = self.number()
        if flags & 0x80000000:
            for _ in range(self.number()):
                self.string()
                self.string()
        return permissions, size, modified


class DirectoryReader:
    INIT, VERSION, CLOSE, OPENDIR, READDIR, REMOVE, MKDIR, RMDIR, REALPATH, RENAME = \
        1, 2, 4, 11, 12, 13, 14, 15, 16, 18
    STATUS, HANDLE, NAME = 101, 102, 104

    def __init__(self, process, cancel):
        self.process = process
        self.cancel = cancel
        self.request_id = 0

    def read(self, length):
        result = bytearray()
        deadline = time.monotonic() + 15
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            while len(result) < length:
                if self.cancel.is_set():
                    raise RuntimeError("Cancelled")
                if time.monotonic() >= deadline:
                    raise RuntimeError("SFTP did not respond")
                if selector.select(0.2):
                    chunk = os.read(self.process.stdout.fileno(), length - len(result))
                    if not chunk:
                        raise RuntimeError("SFTP connection closed")
                    result.extend(chunk)
        return result

    def exchange(self, kind, payload):
        body = bytes([kind]) + payload
        self.process.stdin.write(uint(len(body)) + body)
        self.process.stdin.flush()
        length = int.from_bytes(self.read(4), "big")
        if not 1 <= length <= 1024 * 1024:
            raise ValueError("Invalid SFTP packet size")
        packet = Packet(self.read(length))
        return packet.number(1), packet

    def request(self, kind, payload, expected):
        self.request_id += 1
        response, packet = self.exchange(kind, uint(self.request_id) + payload)
        if packet.number() != self.request_id:
            raise ValueError("Unexpected SFTP request ID")
        if response == self.STATUS:
            status = packet.number()
            if (kind == self.READDIR and status == 1) or (expected == self.STATUS and status == 0):
                return None
            message = os.fsdecode(packet.string())
            raise RuntimeError(f"SFTP: {message or f'status {status}'}")
        if response != expected:
            raise ValueError("Unexpected SFTP response")
        return packet

    def start(self):
        kind, response = self.exchange(self.INIT, uint(3))
        if kind != self.VERSION or response.number() != 3:
            raise ValueError("Server does not support SFTP v3")

    def mkdir(self, path):
        self.request(self.MKDIR, string(os.fsencode(path)) + uint(0), self.STATUS)

    def rename(self, source, target):
        self.request(self.RENAME, string(os.fsencode(source)) + string(os.fsencode(target)), self.STATUS)

    def remove(self, path):
        self.request(self.REMOVE, string(os.fsencode(path)), self.STATUS)

    def rmdir(self, path):
        self.request(self.RMDIR, string(os.fsencode(path)), self.STATUS)

    def delete(self, path, directory):
        """Delete a file, or a folder and everything in it. Symbolic links are removed, not followed."""
        if not directory:
            self.remove(path)
            return
        for name, mode, _, _ in self.read_directory(os.fsencode(path)):
            self.delete(f"{path}/{os.fsdecode(name)}", stat.S_ISDIR(mode))
        self.rmdir(path)

    def read_directory(self, path):
        """Return (name, mode, size, modified) for every entry but . and .., as the server reports them."""
        handle = self.request(self.OPENDIR, string(path), self.HANDLE).string()
        entries = []
        while True:
            batch = self.request(self.READDIR, string(handle), self.NAME)
            if batch is None:
                break
            for _ in range(batch.number()):
                name = batch.string()
                batch.string()  # Human-readable long name is server-dependent.
                mode, size, modified = batch.attributes()
                if name not in (b"", b".", b"..") and b"/" not in name and b"\0" not in name:
                    entries.append((name, mode, size, modified))
        self.request(self.CLOSE, string(handle), self.STATUS)
        return entries

    def list(self, path):
        resolved = self.request(self.REALPATH, string(os.fsencode(path)), self.NAME)
        if resolved.number() != 1:
            raise ValueError("Unexpected SFTP path response")
        canonical = resolved.string()
        if not canonical.startswith(b"/"):
            raise ValueError("SFTP did not return an absolute directory path")
        entries = [(os.fsdecode(name), size, stat.S_ISDIR(mode), modified)
                   for name, mode, size, modified in self.read_directory(canonical)
                   if stat.S_ISDIR(mode) or stat.S_ISREG(mode)]
        return os.fsdecode(canonical), entries


@dataclass
class Tree:
    """What a directory holds, for copying it file by file. Paths are relative to the directory."""
    files: list = field(default_factory=list)          # (relative path, size)
    empty_folders: list = field(default_factory=list)  # folders with nothing to copy inside
    skipped: list = field(default_factory=list)        # links, devices and the like


def list_directory(command, path, cancel, change=None):
    """List path, after applying change (a callable taking the reader) if given."""
    def action(reader):
        if change is not None:
            change(reader)
        return reader.list(path)
    return run_sftp(command, cancel, action)


def walk_directory(command, path, cancel):
    """Return a Tree of everything under path. Symbolic links are skipped, never followed."""
    def action(reader):
        tree = Tree()

        def visit(relative):
            full = f"{path}/{relative}" if relative else path
            holds = False
            for name, mode, size, _ in sorted(reader.read_directory(os.fsencode(full))):
                child = f"{relative}/{os.fsdecode(name)}" if relative else os.fsdecode(name)
                if stat.S_ISDIR(mode):
                    if not visit(child):
                        tree.empty_folders.append(child)
                    holds = True
                elif stat.S_ISREG(mode):
                    tree.files.append((child, size))
                    holds = True
                else:
                    tree.skipped.append(child)
            return holds

        if not visit(""):
            tree.empty_folders.append("")
        return tree
    return run_sftp(command, cancel, action)


def run_sftp(command, cancel, action):
    """Start an SFTP session, run action(reader) and return its result."""
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=errors)
        try:
            reader = DirectoryReader(process, cancel)
            reader.start()
            return action(reader)
        except (OSError, RuntimeError, ValueError) as error:
            diagnostics = os.fsdecode(os.pread(errors.fileno(), 4096, 0)).strip()
            if diagnostics:
                raise RuntimeError(f"{error}: {diagnostics}") from error
            raise
        finally:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
            process.stdout.close()
            if process.poll() is None:
                process.kill()
            process.wait()
