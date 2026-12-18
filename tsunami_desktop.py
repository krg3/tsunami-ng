"""What the GTK and Qt desktop file managers share: choosing a toolkit, and the
wording, colours and actions that do not depend on one."""
from configparser import ConfigParser, Error as ConfigError
from dataclasses import dataclass
from datetime import datetime
import importlib.util
import math
import os
from pathlib import Path, PurePosixPath
import sys

from tsunami_manager import (MAX_RATE_LIMIT, MIN_RATE_LIMIT, TOOLKITS, FileManager, duration, file_size,
                             printable, transfer_rate)
from tsunami_profiles import Bookmark, Connection

ICON = Path(__file__).resolve().parent / "icons" / "tsunami-ng.png"
LAUNCHER = Path(__file__).resolve().parent / "tsunami-ng-gui"
if getattr(sys, "frozen", False):
    # A packaged app (the macOS one), whose executable is the launcher: SSH runs it to ask
    # for passwords, which the tsunami-ng-gui script could not do without the app's Python.
    LAUNCHER = Path(sys.executable)

# Desktops built on Qt, as XDG_CURRENT_DESKTOP and DESKTOP_SESSION name them.
QT_DESKTOPS = {"kde", "plasma", "plasmawayland", "lxqt", "razor", "deepin", "dde", "ukui", "lumina", "trinity"}


def desktop_names(environ=os.environ):
    names = [name.strip().lower() for name in environ.get("XDG_CURRENT_DESKTOP", "").split(":")]
    names.append(environ.get("DESKTOP_SESSION", "").strip().lower().rsplit("/", 1)[-1])
    if environ.get("KDE_FULL_SESSION", "").lower() == "true":
        names.append("kde")
    return [name for name in names if name]


def preferred_toolkit(environ=os.environ):
    return "qt" if any(name in QT_DESKTOPS for name in desktop_names(environ)) else "gtk"


def saved_toolkit(config_path):
    config = ConfigParser(interpolation=None)
    try:
        with open(config_path, encoding="utf-8", errors="surrogateescape") as stream:
            config.read_file(stream)
    except (OSError, ConfigError):
        return "auto"
    choice = config.get("appearance", "toolkit", fallback="auto").strip().lower()
    return choice if choice in TOOLKITS else "auto"


def qt_binding():
    """The installed Qt for Python binding to use, or None."""
    for name in ("PySide6", "PyQt6"):
        if importlib.util.find_spec(name) is not None:
            return name
    return None


def gtk_available():
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk  # noqa: F401
    except (ImportError, ValueError):
        return False
    return True


def choose_toolkit(requested="auto", environ=os.environ):
    """(toolkit, note): the toolkit to start, or None if neither is installed, and anything
    worth telling the user about the choice."""
    available = {"qt": qt_binding() is not None, "gtk": None}

    def usable(toolkit):
        if available[toolkit] is None:
            available[toolkit] = gtk_available()
        return available[toolkit]

    if requested in ("gtk", "qt"):
        if usable(requested):
            return requested, ""
        other = "gtk" if requested == "qt" else "qt"
        missing = ("Qt for Python (python3-pyside6 or python3-pyqt6)" if requested == "qt"
                   else "GTK 3 and PyGObject")
        if usable(other):
            return other, f"{missing} is not installed, so the {other.upper()} interface is used instead"
        return None, f"{missing} is not installed"
    preferred = preferred_toolkit(environ)
    if usable(preferred):
        return preferred, ""
    other = "gtk" if preferred == "qt" else "qt"
    if usable(other):
        note = ("This looks like a Qt desktop; install python3-pyside6 or python3-pyqt6 for a matching interface"
                if preferred == "qt" else "")
        return other, note
    return None, "Install GTK 3 and PyGObject (python3-gi), or Qt for Python (python3-pyside6)"


# Queue and status wording

VERIFIED_TEXT = {"Checking": "Checking…", "Verified": "✓ Verified", "Mismatch": "✗ Mismatch"}
# Mid tones that read on both the light and dark themes.
VERIFIED_COLOURS = {"Verified": "#2f9a5a", "Mismatch": "#d8473b"}

QUEUE_COLUMNS = (("Direction", 90), ("File", 180), ("Destination", 230), ("Size", 85),
                 ("Priority", 75), ("Status", 95), ("Progress", 75), ("Rate", 95), ("ETA", 70))
COMPLETED_COLUMNS = (("Direction", 90), ("File", 180), ("Destination", 230), ("Size", 85),
                     ("Finished", 90), ("Time", 70), ("Average rate", 105), ("Verified", 95))
FAILED_COLUMNS = (("Direction", 90), ("File", 180), ("Destination", 230), ("Size", 85),
                  ("Status", 85), ("When", 90), ("Reason", 320))

QUEUE_BUTTON = {
    "running": ("Stop queue", "media-playback-pause", "Let the current transfer finish, then wait"),
    "stopping": ("Stopping…", "media-playback-pause",
                 "The current transfer will finish, then the queue waits. Click to keep the queue running."),
    "stopped": ("Start queue", "media-playback-start", "Start transferring queued files"),
}

THEME_CHOICES = (("system", "Follow system"), ("light", "Light"), ("dark", "Dark"))
TOOLKIT_CHOICES = (("auto", "Automatic"), ("gtk", "GTK"), ("qt", "Qt"))


@dataclass(frozen=True)
class JobList:
    """One tab of transfers: which jobs it shows, in which columns, and how to order them."""
    key: str
    title: str
    statuses: tuple
    columns: tuple
    row: object
    newest_first: bool      # finished lists show the latest at the top
    verified: int = -1      # column of the checksum result, shown only while checks are on

    def jobs(self, queue):
        jobs = [job for job in queue if job.status in self.statuses]
        if self.newest_first:
            jobs.reverse()  # the queue keeps order, so this keeps ties stable
            jobs.sort(key=lambda job: -job.ended)
        return jobs


def file_rank(entry, folders_first):
    """Where a file list row goes whatever column it is sorted by: .. first, then folders
    if they go before files, then the rest."""
    if entry.name == "..":
        return 0
    return 1 if folders_first and entry.directory else 2


def listing_order(entries, folders_first):
    """Entries in the order a file list shows them before any column is chosen to sort by."""
    return sorted(entries, key=lambda entry: (file_rank(entry, folders_first), entry.name.casefold(), entry.name))


def find_rows(names, text):
    """Find as you type in a file list of these names, in the order shown: the rows whose
    names hold text, ignoring case, and the row to go to, the first whose name starts with
    text if any does (typing "rep" finds report.txt before prepare.txt), else the first found."""
    needle = text.casefold()
    if not needle:
        return [], None
    found = [row for row, name in enumerate(names) if name != ".." and needle in name.casefold()]
    first = next((row for row in found if names[row].casefold().startswith(needle)), found[0] if found else None)
    return found, first


def next_found(found, row, step):
    """The found row after (step 1) or before (step -1) row, round from the end to the start."""
    if not found:
        return None
    if step > 0:
        return next((other for other in found if other > row), found[0])
    return next((other for other in reversed(found) if other < row), found[-1])


def find_status(found, row):
    """What the find bar says: where row is among the rows found."""
    if not found:
        return "No match"
    return f"{found.index(row) + 1} of {len(found)}" if row in found else f"{len(found)} found"


# What each column of a file list sorts by; names break ties.
SORT_KEYS = {
    "name": lambda entry: entry.name.casefold(),
    "size": lambda entry: entry.size,
    "type": lambda entry: not entry.directory,
    "modified": lambda entry: float("-inf") if entry.modified is None else entry.modified,
}


def sorted_listing(entries, folders_first, column=None, descending=False):
    """Entries in the order of a file list sorted by column (a SORT_KEYS name; None for the
    listing's own order), keeping .. and (when chosen) folders on top either way. The lists
    are sorted here rather than by the toolkit, which would compare thousands of rows a pair
    at a time through Python."""
    if column is None:
        return listing_order(entries, folders_first)
    key = SORT_KEYS[column]
    ranks = {}
    for entry in entries:
        ranks.setdefault(file_rank(entry, folders_first), []).append(entry)
    return [entry for rank in sorted(ranks)
            for entry in sorted(ranks[rank], key=lambda entry: (key(entry), entry.name.casefold(), entry.name),
                                reverse=descending)]


# The rate limit sliders run from MIN_RATE_LIMIT to MAX_RATE_LIMIT on a logarithmic scale,
# so 1 MB/s and 1 GB/s are both easy to pick; this many steps make the whole run.
RATE_SLIDER_STEPS = 1000


def rate_from_slider(position):
    """KB/s for a slider position, rounded to two significant figures as a person would pick."""
    span = MAX_RATE_LIMIT / MIN_RATE_LIMIT
    value = MIN_RATE_LIMIT * span ** (min(max(position, 0), RATE_SLIDER_STEPS) / RATE_SLIDER_STEPS)
    step = 10 ** max(0, len(str(int(value))) - 2)
    return max(MIN_RATE_LIMIT, min(MAX_RATE_LIMIT, int(round(value / step) * step)))


def slider_from_rate(kilobytes):
    span = MAX_RATE_LIMIT / MIN_RATE_LIMIT
    kilobytes = max(MIN_RATE_LIMIT, min(MAX_RATE_LIMIT, kilobytes))
    return round(RATE_SLIDER_STEPS * math.log(kilobytes / MIN_RATE_LIMIT) / math.log(span))


def rate_meaning(kilobytes):
    """What a limit in KB/s comes to, as in "80 Mbit/s, 4.6 GB in 8 minutes"."""
    bits = kilobytes * 8 / 1000
    speed = f"{bits / 1000:.3g} Gbit/s" if bits >= 1000 else f"{bits:.3g} Mbit/s"
    per_hour = kilobytes * 3600 / 1e6
    hourly = f"{per_hour / 1000:.3g} TB" if per_hour >= 1000 else f"{per_hour:.3g} GB"
    return f"{speed} · {hourly} an hour"


def when(timestamp):
    moment = datetime.fromtimestamp(timestamp)
    return moment.strftime("%H:%M:%S" if moment.date() == datetime.now().date() else "%Y-%m-%d %H:%M")


def direction_name(job):
    return "Download" if job.direction == "Get" else "Upload"


def completed_row(job):
    folder = job.entry.directory
    return (direction_name(job), printable(job.name), printable(job.destination),
            "Folder" if folder else file_size(job.entry.size), when(job.ended) if job.ended else "",
            duration(job.elapsed) if job.elapsed is not None and not folder else "",
            transfer_rate(job.average) if job.average and not folder else "",
            VERIFIED_TEXT.get(job.verified, job.verified))


def failed_row(job):
    return (direction_name(job), printable(job.name), printable(job.destination),
            "Folder" if job.entry.directory else file_size(job.entry.size), job.status,
            when(job.ended) if job.ended else "",
            printable(job.error) + (f" · {file_size(job.kept)} kept, Retry resumes" if job.kept else ""))


def queue_row(job):
    active = job.status in ("Receiving", "Sending") and not job.entry.directory
    if active:
        progress, rate = f"{job.percent:.0f}%", transfer_rate(job.rate)
        eta = duration(job.eta) if job.eta is not None else ""
    elif job.status == "Done" and not job.entry.directory:
        progress, rate, eta = "100%", transfer_rate(job.average), ""
    else:
        progress = rate = eta = ""
    return (direction_name(job), printable(job.name),
            printable(job.destination), "Folder" if job.entry.directory else file_size(job.entry.size),
            job.priority_name, job.status + (f" · {job.note}" if job.note else ""), progress, rate, eta)


JOB_LISTS = (
    JobList("queue", "Transfer queue", ("Queued", "Receiving", "Sending"), QUEUE_COLUMNS, queue_row, False),
    JobList("completed", "Completed", ("Done",), COMPLETED_COLUMNS, completed_row, True,
            verified=len(COMPLETED_COLUMNS) - 1),
    JobList("failed", "Failed", ("Failed", "Cancelled"), FAILED_COLUMNS, failed_row, True),
)


def queue_estimate(manager):
    """What is left of the whole queue, as text such as "12.3 GiB left in the queue, about 4:05
    at 110.0 MiB/s", or "" when nothing is left. The time uses the speed of what is moving now,
    or of the last file finished while the next one starts. A paused queue counts only the
    file it is finishing; folders still being listed add files not yet counted."""
    active = [job for job in manager.queue if job.status in ("Receiving", "Sending") and not job.entry.directory]
    waiting = [job for job in manager.queue if job.status == "Queued"] if manager.queue_running else []
    remaining = (sum(max(0, job.entry.size - job.done) for job in active)
                 + sum(job.entry.size for job in waiting if not job.entry.directory))
    unlisted = any(job.entry.directory for job in waiting)
    if not remaining and not unlisted:
        return ""
    rates = [job.rate for job in active if job.rate]
    rate = sum(rates) if rates else None
    if rate is None:
        finished = [job for job in manager.queue if job.status == "Done" and job.average]
        rate = max(finished, key=lambda job: job.ended).average if finished else None
    where = "in the queue" if manager.queue_running else "before the queue stops"
    text = f"{'at least ' if unlisted else ''}{file_size(remaining)} left {where}"
    if rate and remaining:
        text += f", about {duration(remaining / rate)} at {transfer_rate(rate)}"
    return text


def status_text(manager, messages):
    queued = sum(job.status == "Queued" for job in manager.queue)
    latest = next((line.message for line in reversed(messages) if not line.detail), "")
    parts = [f"{queued} queued" + {"running": "", "stopping": " (queue stops after this file)",
                                   "stopped": " (queue stopped)"}[manager.queue_state]]
    checking = sum(job.verified in ("Waiting", "Checking") for job in manager.queue)
    if checking:
        parts.append(f"{checking} to verify")
    job = manager.active_transfer
    streaming = [other for other in manager.queue if other.status in ("Receiving", "Sending")]
    if manager.batch is not None and manager.batch.stream and streaming:
        verb = "Receiving" if streaming[0].direction == "Get" else "Sending"
        parts.append(f"{verb} {len(streaming)} small file{'s' * (len(streaming) != 1)} over SSH"
                     + (f": {printable(streaming[0].name)}" if len(streaming) == 1 else ""))
    elif job is not None and not job.entry.directory:
        # The queue list shows this file's own speed and time left; the estimate below is for everything.
        verb = "Receiving" if job.direction == "Get" else "Sending"
        parts.append(f"{verb} {printable(job.name)}: "
                     + (job.note if job.note else f"{job.percent:.0f}% of {file_size(job.entry.size)}"))
    elif latest:
        parts.append(latest)
    estimate = queue_estimate(manager)
    if estimate and (job is not None or streaming or manager.queue_state == "running"):
        parts.append(estimate)
    return "   ·   ".join(parts)


def delete_prompt(entries, remote, queued=0):
    """(question, detail) for confirming a delete; queued is how many waiting transfers it cancels."""
    folders = any(entry.directory for entry in entries)
    if len(entries) == 1:
        kind = "folder" if folders else "file"
        question = f"Delete the {kind} “{printable(entries[0].name)}”?"
    else:
        question = f"Delete these {len(entries)} items?"
    where = "the remote server" if remote else "this computer"
    detail = [f"They will be deleted permanently from {where}." if len(entries) > 1
              else f"It will be deleted permanently from {where}."]
    if folders:
        detail.append("Folders are deleted with everything inside them.")
    if queued:
        detail.append(f"{queued} queued transfer{'s' if queued != 1 else ''} of these items will be "
                      "removed from the queue.")
    if len(entries) > 1:
        shown = [printable(entry.name) + ("/" if entry.directory else "") for entry in entries[:8]]
        if len(entries) > 8:
            shown.append(f"… and {len(entries) - 8} more")
        detail.append("\n".join(shown))
    return question, "\n\n".join(detail)


def describe_bookmark(bookmark):
    return "\n".join(filter(None, (
        bookmark.remote_directory and f"Remote: {bookmark.remote_directory}",
        bookmark.local_directory and f"Local: {bookmark.local_directory}")))


def remote_path_for(target):
    """A remote path typed in the address bar, with ~ meaning the remote home."""
    target = str(target)
    if target == "~":
        return "."
    if target.startswith("~/"):
        return target[2:] or "."
    return target


# Site Manager

SITE_FIELDS = (("host", "Host", "Hostname, IP address or SSH alias"),
               ("username", "SSH username", "Use SSH config or local username"),
               ("ssh_port", "SSH port", "Use SSH config or port 22"),
               ("tsunami_port", "Tsunami port", "46224"),
               ("remote_directory", "Start directory", "Remote home"))
BOOKMARK_FIELDS = (("remote_directory", "Remote directory", "Leave the remote side where it is"),
                   ("local_directory", "Local directory", "Leave the local side where it is"))
SITE_RANK = {"folder": 0, "site": 1, "bookmark": 2}
FOLDER_INFO = "A folder for organizing sites. Drag sites and folders to move them."
ROOT_INFO = ("Choose New site to save a server, or select a site to edit it. "
             "Drag entries to move them between folders.")
SITE_HINT = "Add bookmarks under a site to open its folders directly."
BOOKMARK_HINT = "Connect, or double-click the bookmark, to open these directories."
DELETE_DETAIL = {"folder": "Everything in it is deleted too.", "site": "Its bookmarks are deleted too."}


def site_draft(connection):
    return {"host": connection.host, "username": connection.username,
            "ssh_port": str(connection.ssh_port or ""), "tsunami_port": str(connection.tsunami_port),
            # "." is the remote home, which the empty field's placeholder already says.
            "remote_directory": "" if connection.remote_directory == "." else connection.remote_directory}


# Palettes, as hex colours both toolkits use.
PALETTES = {
    "light": {"window": "#eef2f5", "text": "#213348", "brand": "#182c40", "brand_text": "#f4f8fc",
              "brand_dim": "#d4e5f2", "strip": "#f8fafc", "header": "#e3ebf2", "title": "#233c52",
              "path": "#f6f8fa", "status": "#39546a", "primary": "#126e71", "primary_hover": "#0e585c",
              "primary_text": "#ffffff", "disabled": "#d5e0e4", "disabled_text": "#486071",
              "selected": "#246b77", "base": "#ffffff", "alternate": "#f3f6f9", "button": "#f6f8fa"},
    "dark": {"window": "#1a2129", "text": "#d6e0e9", "brand": "#0f1d2a", "brand_text": "#eef4fa",
             "brand_dim": "#a9bfd1", "strip": "#212a33", "header": "#27323d", "title": "#cfe1ef",
             "path": "#1e262e", "status": "#9db2c4", "primary": "#188a8d", "primary_hover": "#20a2a5",
             "primary_text": "#ffffff", "disabled": "#2c3a43", "disabled_text": "#7f93a0",
             "selected": "#2a7d8a", "base": "#151b22", "alternate": "#1c242c", "button": "#27323d"},
}


def list_actions(manager, job_list, selected):
    """(label, action, enabled) for a transfer list's menu. Priorities, for the queue, are
    added by each front end."""
    removable = [job for job in selected if job.status not in ("Receiving", "Sending")]
    if job_list.key == "queue":
        return [("Remove from queue", lambda: manager.remove_jobs(removable), bool(removable))]
    remove = ("Remove from list", lambda: manager.remove_jobs(removable), bool(removable))
    present = any(job.status in job_list.statuses for job in manager.queue)
    if job_list.key == "completed":
        return [remove, ("Clear completed", lambda: manager.clear_finished(job_list.statuses), present)]
    retry = [job for job in selected if job.status in ("Failed", "Cancelled")]
    return [("Retry", lambda: manager.retry(retry), bool(retry)), remove,
            ("Clear failed", lambda: manager.clear_finished(job_list.statuses), present)]


class DesktopFileManager(FileManager):
    """Actions the GTK and Qt windows share. Each front end supplies the widgets:
    connection_fields(), show_connection(), ask_name(), apply_folder_trees(),
    show_verified_column() and apply_theme()."""

    askpass = LAUNCHER

    def connect(self):
        try:
            settings = Connection.from_fields(**self.connection_fields(), direct=self.direct)
        except ValueError as error:
            self.log(str(error))
            return
        self.use_server(settings)

    def use_server(self, settings, site=None):
        return self.connect_server(settings, site)

    def connect_server(self, connection, site=None):
        if not self.busy:
            self.show_connection(connection)
        return super().connect_server(connection, site)

    def set_folder_trees(self, visible):
        if visible != self.show_folders:
            self.show_folders = visible
            self.config_dirty = True
        self.apply_folder_trees()

    def cancel_operation(self, stop_queue=True):
        # The queue button can start it again, so cancelling never starts the next file by itself.
        super().cancel_operation(stop_queue)

    def choose_folders_first(self, enabled):
        if enabled != self.folders_first:
            self.folders_first, self.config_dirty = enabled, True
            for view in (self.local_view, self.remote_view):
                view.reorder()
        self.save_config()

    def choose_log_beside_queue(self, enabled):
        if enabled != self.log_beside_queue:
            self.log_beside_queue, self.config_dirty = enabled, True
            self.apply_log_layout()
        self.save_config()

    def choose_rate_limit(self, checked):
        """The rate limit box was ticked or cleared. Ticking asks for the limits first; when
        that is cancelled the box goes back to how it was."""
        if checked == self.rate_limited:
            return      # the window setting the box to match, not the person
        if checked:
            chosen = self.ask_rate_limits(self.download_limit, self.upload_limit)
            if chosen is not None:
                self.set_rate_limits(True, *chosen)
        else:
            self.set_rate_limits(False)
        self.show_rate_limit()
        self.save_config()

    def choose_verify(self, enabled):
        self.set_verify(enabled)
        self.show_verified_column(enabled)
        self.save_config()

    def choose_theme(self, theme):
        self.set_gui_theme(theme)
        self.apply_theme(theme)
        self.save_config()

    def choose_compress(self, enabled):
        self.set_compress(enabled)
        self.save_config()

    def choose_toolkit(self, toolkit):
        self.set_toolkit(toolkit)
        self.save_config()

    @property
    def cancellable(self):
        return bool(self.browse_task or self.transfer_task or self.expansions or self.verify_task)

    def saved_sites(self):
        """(sites, current site or None), or None after logging why they could not be read."""
        try:
            sites = self.profiles.load_tree().sites
        except (OSError, ValueError) as error:
            self.log(f"Could not read saved servers: {error}")
            return None
        return sites, next((site for site in sites if site.name == self.current_site), None)

    @property
    def connected_to_site(self):
        return self.current_site is not None and self.managed is not None and not self.starting

    def add_bookmark(self):
        if not self.connected_to_site:
            self.log("Connect to a site saved in the Site Manager to bookmark its directories")
            return
        remote = self.remote_directory
        default = PurePosixPath(remote).name if remote not in ("", ".", "/") else "home" if remote == "." else "root"
        name = self.ask_name("Add bookmark", "Add", default)
        if name is None:
            return
        try:
            bookmark = self.profiles.add_bookmark(self.current_site, Bookmark(name, remote, str(self.local_dir)))
        except (OSError, ValueError) as error:
            self.log(f"Could not add bookmark: {error}")
            return
        self.log(f"Bookmarked {bookmark.remote_directory} and {bookmark.local_directory} "
                 f"as {bookmark.name} on {self.current_site}")

    def navigate(self, remote, target):
        """Open a directory typed into a pane's address bar."""
        if not target:
            return
        if remote:
            if self.managed and not self.starting:
                self.list_remote(remote_path_for(target))
            return
        try:
            self.scan_local((self.local_dir / Path(target).expanduser()).resolve())
        except (OSError, RuntimeError) as error:
            self.log(f"Could not open {target}: {error}")
