"""Connection settings and saved servers shared by both file managers."""
from dataclasses import asdict, dataclass
import fcntl
import json
import os
from pathlib import Path
import tempfile
from typing import Optional


def parse_port(value, label, optional=False):
    if optional and value in (None, ""):
        return None
    value = str(value)
    if not value.isascii() or not value.isdecimal() or len(value) > 5 or not 1 <= int(value) <= 65535:
        raise ValueError(f"{label} must be between 1 and 65535")
    return int(value)


@dataclass(frozen=True)
class Connection:
    host: str
    username: str = ""
    ssh_port: Optional[int] = None
    tsunami_port: int = 46224
    remote_directory: str = "."

    @property
    def target(self):
        return f"{self.username}@{self.host}" if self.username else self.host

    @classmethod
    def from_fields(cls, host, username="", ssh_port=None, tsunami_port=46224,
                    remote_directory=".", *, direct=False):
        host, username = host.strip(), username.strip()
        if not direct and "@" in host:
            embedded, host = host.rsplit("@", 1)
            if username and username != embedded:
                raise ValueError("The SSH username conflicts with the username in the host field")
            username = embedded
            if not username:
                raise ValueError("Enter a username before @ or use the host alone")
        if (not host or host.startswith("-") or any(
                char.isspace() or not char.isprintable() or char in "@/\\" for char in host)):
            raise ValueError("Enter a valid server host or SSH alias")
        if username and any(char.isspace() or not char.isprintable() or char in "@/"
                            for char in username):
            raise ValueError("Enter a valid SSH username")
        directory = remote_directory.strip() or "."
        if directory == "~":
            directory = "."
        elif directory.startswith("~/"):
            directory = directory[2:] or "."
        return cls(host, username, parse_port(ssh_port, "SSH port", optional=True),
                   parse_port(tsunami_port, "Tsunami port"), directory)


class ServerProfiles:
    def __init__(self, config_dir):
        self.path = config_dir / "servers.json"
        self.lock_path = config_dir / "servers.lock"

    def load(self):
        try:
            with self.path.open(encoding="utf-8") as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError("Invalid saved server list")
        try:
            return {name: Connection.from_fields(**values) for name, values in data.items()}
        except (AttributeError, TypeError, ValueError) as error:
            raise ValueError(f"Invalid saved server profile: {error}") from error

    def save(self, name, connection, previous=None):
        name = name.strip()
        if not name or not name.isprintable():
            raise ValueError("Enter a server profile name")
        self._update(name, connection, previous)
        return name

    def delete(self, name):
        self._update(name, None, name)

    def _update(self, name, connection, previous):
        lock = os.open(self.lock_path, os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(lock, "w") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            profiles = self.load()
            if previous is not None and previous not in profiles:
                raise ValueError(f"Server profile {previous!r} no longer exists")
            if name in profiles and name != previous:
                raise ValueError(f"A server profile named {name!r} already exists")
            if previous is not None:
                del profiles[previous]
            if connection is not None:
                profiles[name] = connection
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False,
                                                 dir=self.path.parent) as output:
                    temporary = Path(output.name)
                    json.dump({key: asdict(value) for key, value in profiles.items()},
                              output, indent=2, sort_keys=True)
                    output.write("\n")
                temporary.replace(self.path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
