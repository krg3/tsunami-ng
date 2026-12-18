"""Connection settings, saved sites, folders and bookmarks shared by both file managers."""
from dataclasses import asdict, dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Optional

from tsunami_platform import lock as lock_file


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
        return cls(host, username, parse_port(ssh_port, "SSH port", optional=True),
                   parse_port(tsunami_port, "Tsunami port"), remote_path(remote_directory))

    def same_server(self, other):
        """Whether both reach the same server the same way, whatever directory they start in."""
        return replace(self, remote_directory=".") == replace(other, remote_directory=".")


def remote_path(directory):
    """Normalize a remote directory: SFTP starts in the home directory, so ~ means "."."""
    directory = directory.strip() or "."
    if directory == "~":
        return "."
    if directory.startswith("~/"):
        return directory[2:] or "."
    return directory


def check_name(name, what):
    name = name.strip()
    if not name or not name.isprintable():
        raise ValueError(f"Enter a {what} name")
    if "/" in name:
        raise ValueError(f"A {what} name cannot contain /")
    return name


@dataclass
class Bookmark:
    """Directories to open together; either may be empty to leave that side where it is."""
    name: str
    remote_directory: str = ""
    local_directory: str = ""

    def checked(self):
        name = check_name(self.name, "bookmark")
        remote = self.remote_directory.strip()
        local = self.local_directory.strip()
        if not remote and not local:
            raise ValueError(f"Bookmark {name!r} needs a remote or local directory")
        if local and not Path(local).expanduser().is_absolute():
            raise ValueError(f"The local directory of bookmark {name!r} must be an absolute path")
        return Bookmark(name, remote_path(remote) if remote else "", local)


@dataclass
class Site:
    name: str
    connection: Connection
    folder: str = ""                    # "/"-separated folder path; "" is the top level
    bookmarks: list = field(default_factory=list)


@dataclass
class SiteTree:
    folders: list = field(default_factory=list)   # every folder path, including empty ones
    sites: list = field(default_factory=list)

    def site(self, name):
        return next((site for site in self.sites if site.name == name), None)

    def checked(self):
        """A copy with names and fields validated, and parent folders filled in."""
        folders, names, sites = set(), set(), []
        for path in self.folders:
            folders.update(folder_chain(path))
        for site in self.sites:
            name = check_name(site.name, "site")
            if name in names:
                raise ValueError(f"There is more than one site named {name!r}")
            names.add(name)
            folders.update(folder_chain(site.folder))
            bookmarks, seen = [], set()
            for bookmark in site.bookmarks:
                bookmark = bookmark.checked()
                if bookmark.name in seen:
                    raise ValueError(f"Site {name!r} has more than one bookmark named {bookmark.name!r}")
                seen.add(bookmark.name)
                bookmarks.append(bookmark)
            sites.append(Site(name, site.connection, site.folder, bookmarks))
        return SiteTree(sorted(folders, key=str.casefold), sites)


def folder_chain(path):
    """A folder path and all its parents, e.g. a/b gives a and a/b."""
    if not path:
        return []
    parts = [check_name(part, "folder") for part in path.split("/")]
    return ["/".join(parts[:index]) for index in range(1, len(parts) + 1)]


class ServerProfiles:
    """Saved sites in servers.json.

    Version 1 files are a plain {name: connection} object. Version 2 adds folders
    and bookmarks: {"version": 2, "folders": [...], "sites": {name: {...}}}, where
    each site holds its connection fields plus "folder" and "bookmarks".
    """

    def __init__(self, config_dir):
        self.path = config_dir / "servers.json"
        self.lock_path = config_dir / "servers.lock"

    def read(self):
        """Return (tree, revision); pass the revision to write() to detect changes made meanwhile."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return SiteTree(), None
        revision = hashlib.sha256(raw).hexdigest()
        try:
            data = json.loads(raw)
        except ValueError as error:
            raise ValueError(f"Invalid saved server list: {error}") from error
        if not isinstance(data, dict):
            raise ValueError("Invalid saved server list")
        if data.get("version") == 2:
            folders, entries = data.get("folders", []), data.get("sites", {})
        else:
            folders, entries = [], data
        try:
            sites = []
            for name, values in entries.items():
                values = dict(values)
                folder = values.pop("folder", "")
                bookmarks = [Bookmark(**item) for item in values.pop("bookmarks", [])]
                sites.append(Site(name, Connection.from_fields(**values), folder, bookmarks))
            return SiteTree(list(folders), sites).checked(), revision
        except (AttributeError, TypeError, ValueError) as error:
            raise ValueError(f"Invalid saved server profile: {error}") from error

    def load_tree(self):
        return self.read()[0]

    def load(self):
        return {site.name: site.connection for site in self.load_tree().sites}

    def write(self, tree, revision=False):
        """Replace the saved sites with tree. If revision is given and the file has changed
        since it was read, nothing is written and ValueError is raised."""
        tree = tree.checked()
        with self._locked():
            if revision is not False and self.read()[1] != revision:
                raise ValueError("Saved servers were changed in another window. "
                                 "Close and reopen the Site Manager to see the changes.")
            self._write(tree)
        return tree

    def modify(self, change):
        """Apply change(tree) to the saved sites under the lock, and save the result."""
        with self._locked():
            tree = self.load_tree()
            result = change(tree)
            self._write(tree.checked())
            return result

    def save(self, name, connection, previous=None):
        name = check_name(name, "server profile")

        def change(tree):
            if previous is not None and tree.site(previous) is None:
                raise ValueError(f"Server profile {previous!r} no longer exists")
            if tree.site(name) is not None and name != previous:
                raise ValueError(f"A server profile named {name!r} already exists")
            site = tree.site(previous) if previous is not None else None
            if site is None:
                tree.sites.append(Site(name, connection))
            else:
                # Keep the site's folder and bookmarks when it is edited.
                site.name, site.connection = name, connection
        self.modify(change)
        return name

    def delete(self, name):
        def change(tree):
            if tree.site(name) is None:
                raise ValueError(f"Server profile {name!r} no longer exists")
            tree.sites[:] = [site for site in tree.sites if site.name != name]
        self.modify(change)

    def add_bookmark(self, site_name, bookmark):
        bookmark = bookmark.checked()

        def change(tree):
            site = tree.site(site_name)
            if site is None:
                raise ValueError(f"Site {site_name!r} no longer exists")
            if any(item.name == bookmark.name for item in site.bookmarks):
                raise ValueError(f"Site {site_name!r} already has a bookmark named {bookmark.name!r}")
            site.bookmarks.append(bookmark)
        self.modify(change)
        return bookmark

    def update_bookmark(self, site_name, previous, bookmark):
        """Replace the bookmark named previous with bookmark, keeping its place."""
        bookmark = bookmark.checked()

        def change(tree):
            site = tree.site(site_name)
            if site is None:
                raise ValueError(f"Site {site_name!r} no longer exists")
            names = [item.name for item in site.bookmarks]
            if previous not in names:
                raise ValueError(f"Bookmark {previous!r} no longer exists")
            if bookmark.name != previous and bookmark.name in names:
                raise ValueError(f"Site {site_name!r} already has a bookmark named {bookmark.name!r}")
            site.bookmarks[names.index(previous)] = bookmark
        self.modify(change)
        return bookmark

    def delete_bookmark(self, site_name, name):
        def change(tree):
            site = tree.site(site_name)
            if site is None or not any(item.name == name for item in site.bookmarks):
                raise ValueError(f"Bookmark {name!r} no longer exists")
            site.bookmarks[:] = [item for item in site.bookmarks if item.name != name]
        self.modify(change)

    def _locked(self):
        lock = os.open(self.lock_path, os.O_CREAT | os.O_WRONLY, 0o600)
        stream = os.fdopen(lock, "w")
        lock_file(stream)
        return stream   # closing the file releases the lock

    def _write(self, tree):
        data = {"version": 2, "folders": tree.folders, "sites": {
            site.name: {**asdict(site.connection), "folder": site.folder,
                        "bookmarks": [asdict(bookmark) for bookmark in site.bookmarks]}
            for site in tree.sites}}
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False,
                                             dir=self.path.parent) as output:
                temporary = Path(output.name)
                json.dump(data, output, indent=2, sort_keys=True)
                output.write("\n")
            temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
