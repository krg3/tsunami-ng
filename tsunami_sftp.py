"""Read directories and make simple changes over the SFTP v3 subsystem."""
from collections import deque
from dataclasses import dataclass, field
import os
import stat
import struct
import subprocess
from threading import Lock
import time

from tsunami_platform import capture, pread, wait_readable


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
        while len(result) < length:
            if self.cancel.is_set():
                raise RuntimeError("Cancelled")
            if time.monotonic() >= deadline:
                raise RuntimeError("SFTP did not respond")
            if wait_readable([self.process.stdout], 0.2):
                chunk = os.read(self.process.stdout.fileno(), length - len(result))
                if not chunk:
                    raise RuntimeError("SFTP connection closed")
                result.extend(chunk)
        return result

    def write(self, kind, payload, flush=True):
        body = bytes([kind]) + payload
        self.process.stdin.write(uint(len(body)) + body)
        if flush:
            self.process.stdin.flush()

    def receive(self):
        length = int.from_bytes(self.read(4), "big")
        if not 1 <= length <= 1024 * 1024:
            raise ValueError("Invalid SFTP packet size")
        packet = Packet(self.read(length))
        return packet.number(1), packet

    def exchange(self, kind, payload):
        self.write(kind, payload)
        return self.receive()

    def send(self, kind, payload, flush=True):
        """Send a request without waiting for its answer; returns its ID."""
        self.request_id += 1
        self.write(kind, uint(self.request_id) + payload, flush)
        return self.request_id

    def request(self, kind, payload, expected):
        request_id = self.send(kind, payload)
        response, packet = self.receive()
        if packet.number() != request_id:
            raise ValueError("Unexpected SFTP request ID")
        return self.answer(kind, response, packet, expected)

    def answer(self, kind, response, packet, expected):
        """The packet of an answer of the expected kind, None for the end of a listing or a plain
        success; an error status raises."""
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

    # Reads of a directory kept in flight at once, so that a long listing is not one round
    # trip to the server per hundred or so names. Servers answer the reads of a handle in
    # turn, each with the next names, and with the end of the listing once there are none.
    READ_AHEAD = 16

    def read_directory(self, path):
        """Return (name, mode, size, modified) for every entry but . and .., as the server reports them."""
        handle = self.request(self.OPENDIR, string(path), self.HANDLE).string()
        entries, pending, answers, ended = [], deque(), {}, False
        while pending or not ended:
            if not ended and len(pending) < self.READ_AHEAD:
                while len(pending) < self.READ_AHEAD:
                    pending.append(self.send(self.READDIR, string(handle), flush=False))
                self.process.stdin.flush()
            while pending[0] not in answers:
                response, packet = self.receive()
                request_id = packet.number()
                if request_id not in pending:
                    raise ValueError("Unexpected SFTP request ID")
                answers[request_id] = response, packet
            batch = self.answer(self.READDIR, *answers.pop(pending.popleft()), self.NAME)
            if batch is None or ended:
                ended = True
                continue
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


def list_directory(command, path, cancel, change=None, session=None):
    """List path, after applying change (a callable taking the reader) if given. With a
    session (an SftpSession), through it rather than a new SFTP session of its own."""
    def action(reader):
        if change is not None:
            change(reader)
        return reader.list(path)
    return session.run(cancel, action) if session is not None else run_sftp(command, cancel, action)


class SftpSession:
    """One SFTP session kept open for a connection's listings and changes, so that opening a
    folder does not start an SFTP command first (on Windows, the app itself as ssh, which
    takes a good part of a second). One action at a time; after any failure the session is
    closed, as it may be partway through an answer, and the next action starts another."""

    def __init__(self, command):
        self.command = command      # the SFTP command, or a callable giving it when first needed
        self.lock = Lock()
        self.process = self.reader = self.errors = None

    def run(self, cancel, action):
        if cancel.is_set():
            raise RuntimeError("Cancelled")
        with self.lock:
            if self.process is not None and self.process.poll() is not None:
                self.stop()             # it ended while idle: the server closed it, say
            try:
                if self.process is None:
                    self.errors = capture()
                    command = self.command() if callable(self.command) else self.command
                    self.process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                                    stdout=subprocess.PIPE, stderr=self.errors)
                    self.reader = DirectoryReader(self.process, cancel)
                    self.reader.start()
                self.reader.cancel = cancel
                return action(self.reader)
            except (OSError, RuntimeError, ValueError) as error:
                diagnostics = self.diagnostics()
                self.stop()
                if diagnostics:
                    raise RuntimeError(f"{error}: {diagnostics}") from error
                raise
            except BaseException:
                self.stop()
                raise

    def diagnostics(self):
        try:
            return os.fsdecode(pread(self.errors, 4096, 0)).strip() if self.errors is not None else ""
        except OSError:
            return ""

    def stop(self):
        process, self.process, self.reader = self.process, None, None
        if process is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
            process.stdout.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if self.errors is not None:
            self.errors.close()
            self.errors = None

    def close(self):
        with self.lock:
            self.stop()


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
    with capture() as errors:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=errors)
        try:
            reader = DirectoryReader(process, cancel)
            reader.start()
            return action(reader)
        except (OSError, RuntimeError, ValueError) as error:
            diagnostics = os.fsdecode(pread(errors, 4096, 0)).strip()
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
