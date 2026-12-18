"""Signed builds of the programs uploaded to servers, tsunami and tsunamid, and the build
numbers that tell which of two builds is the newer.

A build is the folder they are in (remote/ once built with make -f Makefile.tui remote),
with a MANIFEST that names its version, its build number (the count of git commits it was
built from, so a later commit always has a higher one), the machine type the programs are
for and their SHA-256 hashes, and MANIFEST.sig, a detached GnuPG signature of the MANIFEST
by the release key. packaging/sign-remote.sh writes both (make -f Makefile.tui sign).
Programs whose MANIFEST does not verify against keys/release-key.gpg are never uploaded.
The macOS app is not signed yet and uploads its programs without a MANIFEST.

    python3 tsunami_release.py check [FOLDER]   verify a build (default: remote/)
    python3 tsunami_release.py show [FOLDER]    print its version and build number
"""
from dataclasses import dataclass, field
from functools import cache
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
KEYRING = ROOT / "keys" / "release-key.gpg"
MANIFEST, SIGNATURE = "MANIFEST", "MANIFEST.sig"
PROGRAMS = ("tsunami", "tsunamid")
FORMAT = "tsunami-ng-remote 1"
# The macOS app has no signed programs to send yet; everywhere else they must be signed.
UNSIGNED_ALLOWED = sys.platform == "darwin"
# What a build is called on the server: r<build>-<start of the MANIFEST's SHA-256> for a
# signed one, u-<start of the programs' SHA-256> for an unsigned one (the macOS app).
SIGNED_NAME = re.compile(r"r([0-9]{1,12})-([0-9a-f]{16})")
UNSIGNED_NAME = re.compile(r"u-[0-9a-f]{16}")
SIGN_HINT = "build and sign them with make -f Makefile.tui sign"


class ReleaseError(RuntimeError):
    pass


def sha256(data):
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Manifest:
    version: str
    build: int
    commit: str
    machine: str
    hashes: dict = field(hash=False)

    @classmethod
    def parse(cls, data):
        try:
            lines = data.decode("ascii").splitlines()
        except UnicodeDecodeError:
            raise ReleaseError("The MANIFEST is not text") from None
        if not lines or lines[0] != FORMAT:
            raise ReleaseError(f"The MANIFEST does not start with {FORMAT!r}")
        values, hashes = {}, {}
        for line in lines[1:]:
            words = line.split()
            if len(words) == 3 and words[0] == "sha256" and re.fullmatch(r"[0-9a-f]{64}", words[1]):
                hashes[words[2]] = words[1]
            elif len(words) == 2 and words[0] in ("version", "build", "commit", "machine"):
                values[words[0]] = words[1]
            elif words:
                raise ReleaseError(f"Unexpected line in the MANIFEST: {line!r}")
        missing = [key for key in ("version", "build", "commit", "machine") if key not in values]
        missing += [program for program in PROGRAMS if program not in hashes]
        if missing or not values["build"].isdigit():
            raise ReleaseError(f"The MANIFEST lacks {', '.join(missing) or 'a numeric build'}")
        return cls(values["version"], int(values["build"]), values["commit"], values["machine"], hashes)


def verify_signature(data, signature, keyring=None):
    """Check a detached signature of data against the release key, and only that key."""
    keyring = keyring or KEYRING
    if not Path(keyring).is_file():
        raise ReleaseError(f"The release key is missing ({keyring})")
    with tempfile.TemporaryDirectory(prefix="tsunami-gpgv-") as home:
        signed, detached = Path(home) / "data", Path(home) / "data.sig"
        signed.write_bytes(data)
        detached.write_bytes(signature)
        # A keyring of its own, in a home folder of its own: no key the user trusts
        # elsewhere can stand in for the release key.
        try:
            result = subprocess.run(
                ["gpgv", "--homedir", home, "--keyring", Path(keyring).resolve().as_posix(), "--status-fd", "1",
                 str(detached), str(signed)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=30)
        except FileNotFoundError:
            raise ReleaseError("gpgv is needed to check the signature of the programs to upload "
                               "(install gpgv or gnupg)") from None
    if result.returncode != 0 or b"[GNUPG:] VALIDSIG " not in result.stdout:
        detail = os.fsdecode(result.stderr).strip().splitlines()
        raise ReleaseError("The MANIFEST's signature does not verify against the release key"
                           + (f": {detail[-1]}" if detail else ""))


@dataclass(frozen=True)
class Release:
    """One build of tsunami and tsunamid to upload."""
    folder: Path
    hashes: dict = field(hash=False)
    manifest: Manifest = None
    manifest_data: bytes = None
    signature: bytes = None

    @property
    def signed(self):
        return self.manifest is not None

    @property
    def build(self):
        return self.manifest.build if self.signed else None

    @property
    def name(self):
        """The folder this build is kept in on servers, in ~/.tsunami-ng."""
        if self.signed:
            return f"r{self.manifest.build}-{sha256(self.manifest_data)[:16]}"
        return "u-" + sha256("".join(self.hashes[p] for p in PROGRAMS).encode())[:16]

    def files(self):
        """The files to upload, as (local path, name in the server's folder)."""
        names = [*PROGRAMS, *((MANIFEST, SIGNATURE) if self.signed else ())]
        return [(self.folder / name, name) for name in names]

    def describe(self):
        if not self.signed:
            return "unsigned build"
        return f"{self.manifest.version} (build {self.manifest.build})"


def build_of(name):
    """The build number in a server folder's name, or None if it is not a signed build."""
    match = SIGNED_NAME.fullmatch(name)
    return int(match[1]) if match else None


def load_release(folder, keyring=None, allow_unsigned=UNSIGNED_ALLOWED):
    """The build in folder, checked: its MANIFEST signed by the release key and the programs
    the ones it names. Raises ReleaseError for anything else."""
    folder = Path(folder)
    stamps = []
    for name in (*PROGRAMS, MANIFEST, SIGNATURE):
        try:
            stat = (folder / name).stat()
            stamps.append((stat.st_mtime_ns, stat.st_size, stat.st_ino))
        except FileNotFoundError:
            stamps.append(None)
    # Checked again only when one of the files changes, as a rebuild changes them.
    return _load_release(folder.resolve(), Path(keyring or KEYRING).resolve(), allow_unsigned, tuple(stamps))


@cache
def _load_release(folder, keyring, allow_unsigned, _stamps):
    for program in PROGRAMS:
        if not (folder / program).is_file():
            raise ReleaseError(f"There is no {program} to upload in {folder}: {SIGN_HINT}")
    hashes = {program: sha256((folder / program).read_bytes()) for program in PROGRAMS}
    if not (folder / MANIFEST).is_file() and not (folder / SIGNATURE).is_file():
        if allow_unsigned:
            return Release(folder, hashes)
        raise ReleaseError(f"The programs to upload in {folder} are not signed, and unsigned "
                           f"programs are never uploaded: {SIGN_HINT}")
    if not (folder / SIGNATURE).is_file():
        raise ReleaseError(f"{folder / MANIFEST} has no signature: {SIGN_HINT}")
    data, signature = (folder / MANIFEST).read_bytes(), (folder / SIGNATURE).read_bytes()
    verify_signature(data, signature, keyring)
    manifest = Manifest.parse(data)
    for program in PROGRAMS:
        if manifest.hashes[program] != hashes[program]:
            raise ReleaseError(f"{folder / program} is not the one its MANIFEST was signed for, "
                               f"so it was rebuilt since: {SIGN_HINT}")
    return Release(folder, hashes, manifest, data, signature)


def candidates(release, names):
    """Of the builds on a server, by folder name, those to try before uploading release:
    newest first, and of the same build number, release's own first. Only a signed build
    ever uses another; a build older than release is never used."""
    if not release.signed:
        return [release.name] if release.name in names else []
    found = [(build_of(name), name) for name in set(names)]
    found = [(build, name) for build, name in found if build is not None and build >= release.build]
    return [name for _, name in sorted(found, key=lambda pair: (-pair[0], pair[1] != release.name, pair[1]))]


def check_newer(name, manifest_data, signature, machine, remote_hashes, keyring=None):
    """Whether a newer signed build found on a server can be used in place of our own: its
    MANIFEST signed by the release key, for this server's machine type, and the programs
    there the ones it names. Returns its Manifest, or raises ReleaseError."""
    verify_signature(manifest_data, signature, keyring)
    manifest = Manifest.parse(manifest_data)
    if f"r{manifest.build}-{sha256(manifest_data)[:16]}" != name:
        raise ReleaseError(f"The MANIFEST in {name} is not the one its name says")
    if manifest.machine != machine:
        raise ReleaseError(f"{name} is for {manifest.machine} servers, not {machine}")
    if any(remote_hashes.get(program) != manifest.hashes[program] for program in PROGRAMS):
        raise ReleaseError(f"The programs in {name} are not the ones its MANIFEST names")
    return manifest


def local_version(folder=ROOT / "remote"):
    """This copy's version and build number, from the MANIFEST of the programs it uploads."""
    try:
        return Manifest.parse((Path(folder) / MANIFEST).read_bytes())
    except (OSError, ReleaseError):
        return None


def main(arguments):
    if not arguments or arguments[0] not in ("check", "show") or len(arguments) > 2:
        print(__doc__.strip().rsplit("\n\n", 1)[-1], file=sys.stderr)
        return 2
    folder = Path(arguments[1] if len(arguments) > 1 else ROOT / "remote")
    try:
        release = load_release(folder, allow_unsigned=False)
    except (OSError, ReleaseError) as error:
        print(f"{folder}: {error}", file=sys.stderr)
        return 1
    manifest = release.manifest
    if arguments[0] == "show":
        print(f"tsunami-ng {manifest.version} build {manifest.build} ({manifest.commit}, {manifest.machine})")
    else:
        print(f"{folder}: signed build {manifest.build} for {manifest.machine}, programs match")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
