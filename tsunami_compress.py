"""Optional compression of large files with zstd or lz4, when both computers have the tool.

Tsunami resends lost blocks from anywhere in a file, so it needs the whole file, of
known size, before sending. A file worth compressing is therefore compressed to a
temporary copy, which is sent and then decompressed on the other side. To keep that
from costing time on data that does not shrink, a file is only compressed when:

  - it is at least MIN_SIZE (smaller files are never worth the extra steps);
  - samples taken across it shrink to WORTHWHILE of their size or better (the early exit);
  - the running ratio while compressing stays near that (otherwise compression stops);
  - and the finished copy is WORTHWHILE of the original or smaller.

Otherwise the original is sent as usual.
"""
from functools import cache
import os
import shlex
import shutil
import subprocess

from tsunami_platform import pread

MIN_SIZE = 10 << 20         # files smaller than this are never compressed
WORTHWHILE = 0.90           # the compressed copy must be at most this fraction of the original
RUNNING_LIMIT = 0.95        # stop compressing once the running ratio is worse than this
RUNNING_AFTER = 32 << 20    # where the running ratio starts being measured
RUNNING_WINDOW = 128 << 20  # and how much more is read before it counts
# The compressor holds back some output while it works, so the running ratio compares what
# it wrote with what it read since RUNNING_AFTER, which that delay does not skew.
SAMPLES = 8                 # 1 MiB samples spread across the file for the early exit
SAMPLE_SIZE = 1 << 20

TOOLS = {
    # Fast settings: compression has to keep ahead of the network to be worth it.
    "zstd": {"compress": ["zstd", "-q", "-3", "-T4", "-c"], "decompress": ["zstd", "-q", "-d", "-c"],
             "suffix": ".zst"},
    "lz4": {"compress": ["lz4", "-q", "-1", "-c"], "decompress": ["lz4", "-q", "-d", "-c"], "suffix": ".lz4"},
}
PREFERENCE = ("zstd", "lz4")

# Lists the tools the server has, one per line.
REMOTE_TOOLS = 'for tool in zstd lz4; do command -v "$tool" >/dev/null 2>&1 && echo "$tool"; done; :'


@cache
def local_tools():
    return frozenset(name for name in PREFERENCE if shutil.which(name))


def choose(local, remote):
    """The tool to use when both sides have it, or None."""
    return next((name for name in PREFERENCE if name in local and name in remote), None)


def percent(packed, size):
    return f"{100 * packed / size:.0f}%" if size else "?"


class Skipped(Exception):
    """Compression is not worthwhile for this file; send the original."""


def input_position(pid):
    """How far a compressor has read its standard input, from /proc; None if unknown."""
    try:
        with open(f"/proc/{pid}/fdinfo/0", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("pos:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def sample_ratio(tool, path, size):
    """How well samples from across the file compress, as a fraction of their size."""
    last = max(0, size // SAMPLE_SIZE - 1)
    with open(path, "rb") as stream:
        data = b"".join(pread(stream, SAMPLE_SIZE, (last * index // (SAMPLES - 1)) * SAMPLE_SIZE)
                        for index in range(SAMPLES))
    packed = subprocess.run(TOOLS[tool]["compress"], input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, check=True).stdout
    return len(packed) / len(data) if data else 1.0


def compress_local(tool, source, target, size, cancel, report=None):
    """Compress source into target; returns its size, or raises Skipped (target removed) when the
    file does not shrink enough. report is called with the bytes read so far."""
    try:
        ratio = sample_ratio(tool, source, size)
    except (OSError, subprocess.CalledProcessError) as error:
        raise Skipped(f"could not test compression ({error})") from error
    if ratio > WORTHWHILE:
        raise Skipped(f"samples only compress to {ratio:.0%}")
    try:
        with open(source, "rb") as stream, open(target, "wb") as out:
            process = subprocess.Popen(TOOLS[tool]["compress"], stdin=stream, stdout=out,
                                       stderr=subprocess.PIPE)
            baseline = None
            try:
                while process.poll() is None:
                    if cancel.wait(0.25):
                        raise RuntimeError("Cancelled")
                    read = input_position(process.pid)
                    if read is None:
                        continue
                    if report is not None:
                        report(read)
                    written = os.fstat(out.fileno()).st_size
                    if baseline is None:
                        if read >= RUNNING_AFTER:
                            baseline = read, written
                    elif read - baseline[0] >= RUNNING_WINDOW:
                        grown = written - baseline[1]
                        if grown > (read - baseline[0]) * RUNNING_LIMIT:
                            raise Skipped(f"stopped compressing after {read >> 20} MiB, at "
                                          f"{percent(grown, read - baseline[0])}")
            finally:
                if process.poll() is None:
                    process.kill()
                errors = process.communicate()[1]
        if process.returncode:
            raise Skipped(f"{tool} failed: {os.fsdecode(errors).strip() or process.returncode}")
        packed = os.path.getsize(target)
        if packed > size * WORTHWHILE:
            raise Skipped(f"only compresses to {percent(packed, size)}")
        return packed
    except BaseException:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise


def decompress_local(tool, source, target, cancel):
    with open(source, "rb") as stream, open(target, "wb") as out:
        process = subprocess.Popen(TOOLS[tool]["decompress"], stdin=stream, stdout=out, stderr=subprocess.PIPE)
        try:
            while process.poll() is None:
                if cancel.wait(0.1):
                    raise RuntimeError("Cancelled")
        finally:
            if process.poll() is None:
                process.kill()
            errors = process.communicate()[1]
    if process.returncode:
        raise OSError(f"Could not decompress with {tool}: {os.fsdecode(errors).strip() or process.returncode}")


def remote_compress_script(tool, source, work):
    """Compress a file on the server into work, the same way as compress_local. Prints PROGRESS
    lines with the bytes read, then COMPRESSED <size> <path> or SKIPPED <reason>."""
    compress = " ".join(TOOLS[tool]["compress"])
    out = shlex.quote(f"{work}/c{TOOLS[tool]['suffix']}")
    return f"""
        set -u
        src={shlex.quote(str(source))}
        out={out}
        pid=
        stop() {{
            [ -n "$pid" ] && kill "$pid" 2>/dev/null
            rm -f -- "$out"
        }}
        # If the SSH command is stopped, the next PROGRESS line fails; take the compressor down too.
        trap 'stop; exit 1' HUP INT TERM PIPE
        rm -f -- "$out"
        size=$(stat -L -c %s -- "$src" 2>/dev/null) || {{ echo "SKIPPED the file cannot be read"; exit 0; }}
        last=$((size / {SAMPLE_SIZE} - 1))
        [ "$last" -ge 0 ] || last=0
        packed=$(i=0
                 while [ "$i" -lt {SAMPLES} ]; do
                     dd if="$src" bs={SAMPLE_SIZE} skip=$((last * i / {SAMPLES - 1})) count=1 2>/dev/null
                     i=$((i + 1))
                 done | {compress} | wc -c)
        if [ $((packed * 100)) -gt $(({SAMPLES * SAMPLE_SIZE} * {round(WORTHWHILE * 100)})) ]; then
            echo "SKIPPED samples only compress to $((packed * 100 / ({SAMPLES * SAMPLE_SIZE})))%"
            exit 0
        fi
        {compress} <"$src" >"$out" 2>/dev/null &
        pid=$!
        base_read=
        base_written=
        while kill -0 "$pid" 2>/dev/null; do
            sleep 0.25
            read=$(sed -n 's/^pos:[[:space:]]*//p' "/proc/$pid/fdinfo/0" 2>/dev/null)
            [ -n "$read" ] || continue
            written=$(stat -c %s -- "$out" 2>/dev/null || echo 0)
            echo "PROGRESS $read" || {{ stop; exit 1; }}
            if [ -z "$base_read" ]; then
                if [ "$read" -ge {RUNNING_AFTER} ]; then
                    base_read=$read
                    base_written=$written
                fi
            elif [ $((read - base_read)) -ge {RUNNING_WINDOW} ] &&
                 [ $(((written - base_written) * 100)) -gt $(((read - base_read) * {round(RUNNING_LIMIT * 100)})) ]; then
                stop
                wait "$pid" 2>/dev/null
                echo "SKIPPED stopped compressing after $((read >> 20)) MiB, at $(((written - base_written) * 100 / (read - base_read)))%"
                exit 0
            fi
        done
        if ! wait "$pid"; then
            rm -f -- "$out"
            echo "SKIPPED {tool} failed on the server"
            exit 0
        fi
        final=$(stat -c %s -- "$out")
        if [ $((final * 100)) -gt $((size * {round(WORTHWHILE * 100)})) ]; then
            rm -f -- "$out"
            echo "SKIPPED only compresses to $((final * 100 / size))%"
            exit 0
        fi
        printf 'COMPRESSED %s %s\\n' "$final" "$out"
    """


def remote_install_script(tool, packed, destination, size):
    """Decompress an uploaded copy on the server into place, never replacing an existing file."""
    decompress = " ".join(TOOLS[tool]["decompress"])
    return f"""
        set -u
        packed={shlex.quote(str(packed))}
        dest={shlex.quote(str(destination))}
        stage=
        cleanup() {{
            [ -n "$stage" ] && rm -rf -- "$stage"
            rm -f -- "$packed"
        }}
        trap cleanup EXIT
        trap 'exit 1' HUP INT TERM
        if [ -e "$dest" ] || [ -L "$dest" ]; then
            echo "Remote destination already exists: $dest" >&2
            exit 1
        fi
        stage=$(mktemp -d -- "$(dirname -- "$dest")/.tsunami-ng.XXXXXXXXXX") || exit 1
        if ! {decompress} <"$packed" >"$stage/download"; then
            echo "Could not decompress the upload with {tool} on the server" >&2
            exit 1
        fi
        if [ "$(stat -c %s -- "$stage/download")" != {int(size)} ]; then
            echo "Uploaded size differs from the queued file size after decompression" >&2
            exit 1
        fi
        ln -T -- "$stage/download" "$dest"
    """
