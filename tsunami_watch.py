"""tsunami-ng-watch: sends new files in watched folders to servers, unattended.

Each server gets a Sender, the file managers' FileManager without a window: it does the
transfers, checks and moves. This module adds what running unattended needs: reconnecting,
trying failed files again, remembering what was sent, and sending reports.
"""
import argparse
from configparser import ConfigParser, Error as ConfigError
from dataclasses import dataclass, field
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path, PurePosixPath
import plistlib
import shlex
import signal
import subprocess
import sys
import threading
import time

from tsunami_folders import DEFAULT_IGNORE, Folder, signature
from tsunami_manager import FileEntry, FileManager, Transfer, add_program_options, duration, find_programs, printable, start_debug
from tsunami_notify import REPORTS, SECURITY_PORTS, Apprise, Event, Mail, MailSettings, Notifier, addresses, plural
from tsunami_profiles import Connection, ServerProfiles, parse_port
from tsunami_platform import lock as lock_file
from tsunami_ssh import SSH
from tsunami_resume import ResumeStore

CONNECT_DELAYS = (15, 30, 60, 120, 300, 600)    # seconds between attempts to reach a server
FILE_DELAYS = (30, 120, 600, 3600)              # and to send a file that failed
REPORT_CONNECTION = 5   # failed attempts in a row before an unreachable server is reported
REPORT_FILE = 3         # and before a file that keeps failing is
IDLE_DISCONNECT = 300   # seconds without work before the SSH session is closed
CHECK_SESSION = 30      # seconds of idleness after which a session is checked before it is used
QUEUE = 1000            # most files handed to the transfer queue at a time
FORGET = 30 * 86400     # seconds after which files no longer in the folder are forgotten
SERVICE = "tsunami-ng-watch"
LAUNCHD_LABEL = "local.tsunami-ng.watch"

EXAMPLE = """\
# Settings of tsunami-ng-watch. After a change, check it with "tsunami-ng-watch check" and
# apply it with "tsunami-ng-watch install". Lines starting with # are comments.

# One section per watched folder, under any name you like.
#[camera]
#folder = ~/Outbox
#
# A server saved in Tsunami NG, or user@host, or a host from ~/.ssh/config. Nobody is there to
# type a password, so logging in has to work with an SSH key alone.
#server = My Server
#
# The folder on the server; relative to the home folder unless it starts with /.
#remote = incoming
#
# copy (the default), or move to delete each file here once its copy on the server is checked (SHA-256).
#action = copy
#
# The rest is optional; these are the defaults.
# Include folders in the folder:
#subfolders = yes
# Include names starting with a dot:
#hidden = no
# Seconds a file must stay unchanged before it is sent:
#settle = 10
# auto, events (told of changes by the system) or scan (read the folder regularly):
#method = auto
# Seconds between readings when scanning:
#interval = 5
# Names to leave alone, separated by spaces:
#ignore = {ignore}
# Check copies with SHA-256 too; moves always are:
#verify = yes
# With move, keep subfolders that have become empty:
#keep_folders = no
# Include this folder in reports:
#notify = yes

# Optional: reports by email.
#[email]
#server = smtp.example.com
# starttls (usually port 587), tls (usually port 465) or none:
#security = starttls
#port = 587
#username = me@example.com
#password = secret
# Or keep the password in a file of its own:
#password_file = ~/.config/tsunami-ng/smtp-password
#from = Tsunami NG <me@example.com>
#to = me@example.com, someone@example.org
#
# all, success or failure:
#reports = all
# Only for a mail server whose certificate comes from a private authority:
#ca_file = /path/to/ca.pem

# Optional: short reports through Apprise, to a phone or chat. One address per line, indented;
# see https://github.com/caronc/apprise/wiki for the services and their addresses.
#[apprise]
#urls =
#    ntfy://ntfy.example.com/my-topic
#    tgram://bottoken/chatid
#
# all, success or failure:
#reports = all
""".format(ignore=" ".join(DEFAULT_IGNORE))


class ConfigProblem(Exception):
    """Something in watch.conf, or around it, that the user has to put right."""


# ---------------------------------------------------------------------------------------------
# Settings


@dataclass(frozen=True)
class Watch:
    name: str
    folder: Path
    connection: Connection
    remote: str
    move: bool = False
    subfolders: bool = True
    hidden: bool = False
    settle: float = 10
    method: str = "auto"
    interval: float = 5
    ignore: tuple = DEFAULT_IGNORE
    verify: bool = True
    keep_folders: bool = False
    notify: bool = True

    @property
    def key(self):
        """Identifies what was sent where, so a new destination gets every file again."""
        return "\0".join((str(self.folder), self.connection.target, str(self.connection.ssh_port or ""), self.remote))


@dataclass
class Settings:
    watches: list = field(default_factory=list)
    channels: list = field(default_factory=list)     # where reports go: Mail and Apprise


class Section:
    """Reads one section, naming the section and key in every complaint."""

    def __init__(self, name, values):
        self.name, self.values, self.used = name, values, set()

    def problem(self, key, text):
        return ConfigProblem(f"[{self.name}] {key}: {text}")

    def text(self, key, default=None):
        self.used.add(key)
        value = self.values.get(key, "").strip()
        if not value and default is None:
            raise self.problem(key, "is missing")
        return value or default

    def choice(self, key, choices, default=None):
        value = self.text(key, default).lower()
        if value not in choices:
            raise self.problem(key, f"{value!r} is not one of {', '.join(choices)}")
        return value

    def flag(self, key, default):
        return self.choice(key, ("yes", "no"), "yes" if default else "no") == "yes"

    def seconds(self, key, default, least):
        try:
            value = float(self.text(key, str(default)))
        except ValueError:
            value = -1
        if not least <= value <= 86400:
            raise self.problem(key, f"must be a number of seconds from {least} to 86400")
        return value

    def finish(self):
        unknown = sorted(set(self.values) - self.used)
        if unknown:
            raise self.problem(unknown[0], "is not a setting; check the spelling")


def read_watch(section, sites):
    folder = Path(os.path.abspath(os.path.expanduser(section.text("folder"))))
    server = section.text("server")
    if server in sites:
        connection = sites[server]
    else:
        try:
            connection = Connection.from_fields(server)
        except ValueError:
            raise section.problem("server", f"{server!r} is neither a saved server nor a host name") from None
    remote = section.text("remote")
    if remote == "~" or remote.startswith("~/"):
        remote = remote[2:] or "."
    move = section.choice("action", ("copy", "move"), "copy") == "move"
    if move and os.path.realpath(folder) in ("/", os.path.realpath(Path.home())):
        raise section.problem("action", f"will not move everything out of {folder}; watch a folder of its own")
    watch = Watch(section.name, folder, connection, remote, move,
                  subfolders=section.flag("subfolders", True), hidden=section.flag("hidden", False),
                  settle=section.seconds("settle", 10, 1),
                  method=section.choice("method", ("auto", "events", "scan"), "auto"),
                  interval=section.seconds("interval", 5, 1),
                  ignore=tuple(section.text("ignore", " ".join(DEFAULT_IGNORE)).split()),
                  verify=section.flag("verify", True), keep_folders=section.flag("keep_folders", False),
                  notify=section.flag("notify", True))
    section.finish()
    return watch


def read_mail(section, path):
    security = section.choice("security", tuple(SECURITY_PORTS), "starttls")
    try:
        port = parse_port(section.text("port", str(SECURITY_PORTS[security])), "It")
        sender = addresses(section.text("from"), "from")
        recipients = addresses(section.text("to"), "to")
    except ValueError as error:
        raise ConfigProblem(f"[email] {error}") from None
    if len(sender) != 1:
        raise section.problem("from", "must be one address")
    username, password = section.text("username", ""), section.text("password", "")
    password_file = section.text("password_file", "")
    if password and password_file:
        raise section.problem("password_file", "give either this or password, not both")
    secret = path if password else None
    if password_file:
        secret = path.parent / Path(password_file).expanduser()
        try:
            password = secret.read_text(encoding="utf-8").split("\n", 1)[0].strip()
        except (OSError, UnicodeError) as error:
            raise section.problem("password_file", str(error)) from None
    if secret and secret.stat().st_mode & 0o077:
        raise ConfigProblem(f"Others can read the mail password in {secret}; run: chmod 600 {shlex.quote(str(secret))}")
    if bool(username) != bool(password):
        raise section.problem("password" if username else "username", "is missing")
    if username and security == "none":
        raise section.problem("security", "must be starttls or tls when there is a password to send")
    ca_file = section.text("ca_file", "")
    if ca_file:
        ca_file = str(path.parent / Path(ca_file).expanduser())
        if not os.path.isfile(ca_file):
            raise section.problem("ca_file", f"{ca_file} is not there")
    settings = MailSettings(section.text("server"), section.text("from"), recipients, security, port, username,
                            password, ca_file, section.choice("reports", REPORTS, "all"))
    section.finish()
    return Mail(settings)


def read_apprise(section, path):
    urls = section.text("urls").split()
    if path.stat().st_mode & 0o077:
        raise ConfigProblem(f"Others can read the addresses of your notification services in {path}, which may hold "
                            f"passwords; run: chmod 600 {shlex.quote(str(path))}")
    reports = section.choice("reports", REPORTS, "all")
    section.finish()
    try:
        return [Apprise(url, reports) for url in dict.fromkeys(urls)]
    except ValueError as error:
        raise section.problem("urls", str(error)) from None


def check_overlaps(watches):
    """Two watches may copy the same files to different places, but not if one of them moves them away."""
    for index, one in enumerate(watches):
        for other in watches[index + 1:]:
            first, second = (Path(os.path.realpath(watch.folder)) for watch in (one, other))
            nested = first == second or first in second.parents or second in first.parents
            if nested and (one.move or other.move):
                raise ConfigProblem(f"[{one.name}] and [{other.name}] watch the same files, and one moves them away")
            if nested and one.key == other.key:
                raise ConfigProblem(f"[{one.name}] and [{other.name}] are the same")


def read_settings(path, config_dir):
    parser = ConfigParser(interpolation=None, default_section="\0")
    try:
        with open(path, encoding="utf-8") as stream:
            parser.read_file(stream)
    except FileNotFoundError:
        raise ConfigProblem(f"There is no {path} yet; run: {SERVICE} init") from None
    except (OSError, UnicodeError, ConfigError) as error:
        raise ConfigProblem(f"Could not read {path}: {error}") from None
    try:
        sites = ServerProfiles(config_dir).load()
    except (OSError, ValueError) as error:
        raise ConfigProblem(str(error)) from None
    settings = Settings()
    for name in parser.sections():
        section = Section(name, dict(parser[name]))
        if name == "email":
            settings.channels.append(read_mail(section, Path(path)))
        elif name == "apprise":
            settings.channels += read_apprise(section, Path(path))
        else:
            settings.watches.append(read_watch(section, sites))
    if not settings.watches:
        raise ConfigProblem(f"No folders to watch in {path}; add a section for one")
    check_overlaps(settings.watches)
    return settings


# ---------------------------------------------------------------------------------------------
# What was sent


class Memory:
    """Files already dealt with, per watch: name -> [size, mtime_ns, outcome, when]. Losing this is
    harmless: files already on the server are compared with the local ones instead of sent again."""

    SAVE_EVERY = 2.0

    def __init__(self, path, log):
        self.path, self.log = Path(path), log
        self.dirty, self.saved = False, 0.0
        try:
            loaded = json.loads(self.path.read_text())
            self.watches = {key: dict(files) for key, files in loaded.items()}
        except (OSError, ValueError, TypeError, AttributeError):
            self.watches = {}

    def knows(self, watch, name, found):
        record = self.watches.get(watch.key, {}).get(name)
        return record is not None and tuple(record[:2]) == tuple(found)

    def record(self, watch, name, found, outcome):
        self.watches.setdefault(watch.key, {})[name] = [*found, outcome, int(time.time())]
        self.dirty = True

    def prune(self, watch, present):
        """Forget files long gone. Not at once: a share that is not mounted looks like an empty folder."""
        files, oldest = self.watches.get(watch.key, {}), time.time() - FORGET
        for name in [name for name, record in files.items() if name not in present and record[3] < oldest]:
            del files[name]
            self.dirty = True

    def save(self, force=False):
        if not self.dirty or (not force and time.monotonic() - self.saved < self.SAVE_EVERY):
            return
        self.dirty, self.saved = False, time.monotonic()
        try:
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.watches))
            os.replace(temporary, self.path)
        except OSError as error:
            self.log(f"Could not save the list of sent files: {error}")


# ---------------------------------------------------------------------------------------------
# Sending


def reason_in(text):
    """The line of a failed transfer's output that says why, past what the programs always print."""
    usual = ("Remote Tsunami log:", "TSUNAMI-NG-", "Sending UDP to", " listening on ")
    return next((line.strip() for line in text.splitlines()
                 if line.strip() and not any(part in line for part in usual)), "")


@dataclass
class Item:
    """A file to deliver, until it is delivered or given up."""
    watch: Watch
    folder: Folder
    name: str
    path: Path
    signature: tuple
    attempts: int = 0
    retry_at: float = 0.0
    job: object = None
    sent: object = None         # the finished Transfer that carried the data, for the report
    existing: bool = False      # the server had a file of this name already
    reported: bool = False


class Sender(FileManager):
    """Delivers files to one server, connecting when there are some and for as long as there are."""

    def __init__(self, programs, connection, state_dir, log, memory, report, wake):
        self.write_log = log
        self.last_message = ""
        client, local_server, server_binary, client_binary = programs
        super().__init__(client, state_dir, local_server, server_binary, client_binary, False)
        self.askpass = "/usr/bin/false"     # nobody is there to answer; see connect_graphical
        self.host, self.username = connection.host, connection.username
        self.ssh_port, self.port = connection.ssh_port, connection.tsunami_port
        self.compress, self.verify = True, False    # each job says whether it is checked
        # The file managers keep their own list of partial files; sharing it would lose entries.
        name = "".join(c if c.isalnum() else "-" for c in f"{connection.target}-{connection.ssh_port or 22}")
        self.resumes = ResumeStore(state_dir / f"resume-{name}.json")
        self.memory, self.report, self.wake = memory, report, wake
        self.items = {}             # (watch name, file name) -> Item
        self.jobs = {}              # id of a Transfer in the queue -> its Item
        self.home = "."
        self.suspect = False        # a transfer failed; find out if the session still works
        self.failures = 0           # attempts to connect that failed in a row
        self.next_try = 0.0
        self.used = 0.0             # when the session last worked
        self.start()

    # FileManager's settings, local pane and remote listing are for people.
    def read_config(self):
        pass

    def save_config(self):
        pass

    def scan_local(self, directory):
        pass

    def shows_new_remote_entry(self, path):
        return False

    def log(self, message, details=""):
        self.last_message = printable(message)
        self.write_log(message, details)

    def add(self, watch, folder, name, path, found):
        self.items[watch.name, name] = Item(watch, folder, name, path, found)

    def has(self, watch, name):
        return (watch.name, name) in self.items

    # -- The connection

    @property
    def connected(self):
        return self.managed is not None and not self.starting

    def connect_graphical(self):
        """Log in without a chance to ask anything: an SSH key must do, and the host key be known."""
        session = self.managed
        session.ssh_options = [*session.ssh_options, "-o", "BatchMode=yes"]
        session.authenticate(self.browse_cancel, self.askpass)
        return session.connect(self.remote_directory, self.browse_cancel)

    def session_works(self):
        """Whether the SSH master is still there; it ends itself when the server stops answering."""
        if self.managed is None:
            return False
        command = [*SSH, *self.managed.ssh_options, "-S", self.managed.control, "-O", "check", "--",
                   self.managed.target]
        try:
            return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=5).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def connect_now(self, now):
        self.log(f"Connecting to {self.ssh_target} to send {plural(len(self.items), 'file')}")
        self.remote_directory = "."
        self.begin_connection()
        if self.managed is None:
            self.connection_failed(now)

    def connection_failed(self, now):
        delay = CONNECT_DELAYS[min(self.failures, len(CONNECT_DELAYS) - 1)]
        self.failures += 1
        self.next_try = now + delay
        reason = self.last_message
        self.log(f"Trying {self.ssh_target} again in {duration(delay)}")
        if self.failures == REPORT_CONNECTION:
            # One report per outage, by way of a watch that has files waiting.
            item = next((item for item in self.items.values() if item.watch.notify), None)
            if item:
                self.report(Event(item.watch.name, self.ssh_target, ended=time.time(), problem=(
                    f"{plural(self.failures, 'attempt')} to connect failed, with "
                    f"{plural(len(self.items), 'file')} waiting. Still trying. {reason}")))

    def session_lost(self, now):
        self.log(f"The connection to {self.ssh_target} was lost")
        self.stop_remote()
        self.next_try = now + CONNECT_DELAYS[0]
        self.suspect = False

    # -- Transfers

    def next_job(self):
        return None if self.suspect else super().next_job()

    def submit(self, item, now):
        found = signature(item.path)
        if found != item.signature:
            # Deleted or changed since it was found; a changed one starts over.
            self.drop(item)
            return
        watch = item.watch
        remote = PurePosixPath(self.home) / watch.remote / item.name
        top = item.name.split("/", 1)[0] if "/" in item.name else ""
        job = Transfer("Put", FileEntry(item.path.name, found[0]), item.path, str(remote), label=item.name,
                       move=watch.move, move_root=str(Path(item.folder.root or watch.folder) / top)
                       if watch.move and top and not watch.keep_folders else "")
        try:
            added = self.add_job(job)
        except ValueError as error:
            self.give_up(item, str(error))
            return
        if added:
            item.job, item.existing = job, False
            self.jobs[id(job)] = item
        else:
            item.retry_at = now + FILE_DELAYS[0]    # another watch is sending a file to the same place

    def item_of(self, job):
        return self.jobs.get(id(job))

    def finish_job(self, job, details=""):
        super().finish_job(job, details)
        item = self.item_of(job)
        if item:
            item.sent = job
            if item.watch.verify and not job.verified:
                job.verified = "Waiting"

    def fail_job(self, job, error):
        item = self.item_of(job)
        if item and "already exists" in str(error).lower():
            # Perhaps from an earlier run that could not finish: compare rather than send it again.
            item.existing = True
            self.log(f"{job.name} is already on the server; comparing the two")
            job.end("Done")
            job.verified = "Waiting"
            if job is self.active_transfer:
                self.active_transfer = None
            return
        super().fail_job(job, error)
        job.error = reason_in(str(error)) or job.error
        self.suspect = True

    def record_check(self, job, local, remote, problem):
        item = self.item_of(job)
        if item and item.existing and local and remote and local != remote:
            job.verified = "Mismatch"
            return      # give_up says what this means
        super().record_check(job, local, remote, problem)

    def remove_originals(self, jobs):
        """Delete originals, except ones that changed after the check read them."""
        unchanged = []
        for job in jobs:
            item = self.item_of(job)
            if item and signature(job.local) not in (None, item.signature):
                self.log(f"Kept the original of {job.name}: it changed after it was sent")
            else:
                unchanged.append(job)
        super().remove_originals(unchanged)

    # -- Results

    def drop(self, item):
        """Stop tracking item, and look whether its file is there in another version."""
        self.items.pop((item.watch.name, item.name), None)
        item.folder.recheck(item.name)

    def event(self, item, **values):
        job = item.sent
        if job is not None:
            packed = "" if job.compression.startswith("sent uncompressed") else job.compression
            notes = [packed, "resumed" if job.resumed else ""]
            values.setdefault("note", "; ".join(note for note in notes if note))
            values.update(started=job.ended - (job.elapsed or 0), ended=job.ended, elapsed=job.elapsed or 0,
                          average=job.average or 0)
        else:
            values.setdefault("ended", time.time())
        remote = PurePosixPath(self.home) / item.watch.remote / item.name
        return Event(item.watch.name, self.ssh_target, item.name, str(remote), item.signature[0], **values)

    def tell(self, item, **values):
        if item.watch.notify:
            self.report(self.event(item, **values))

    def delivered(self, item, checked):
        left = signature(item.path)
        moved = item.watch.move and left is None
        self.memory.record(item.watch, item.name, item.signature, "sent")
        action = "Moved" if moved else "Copied" if item.sent else "Already there"
        values = {"action": action, "checked": checked}
        if moved and not item.sent:
            values["note"] = "it was already on the server"
        self.tell(item, **values)
        if item.watch.move and left == item.signature:
            self.tell(item, problem="It was copied, but the original could not be deleted")
        self.drop(item)

    def give_up(self, item, problem):
        """Leave this version of the file alone from now on."""
        self.log(f"Not sending {item.name}: {problem}")
        self.memory.record(item.watch, item.name, item.signature, "refused")
        self.tell(item, problem=problem)
        self.drop(item)

    def try_later(self, item, problem, now):
        delay = FILE_DELAYS[min(item.attempts, len(FILE_DELAYS) - 1)]
        item.attempts += 1
        item.retry_at = now + delay
        self.log(f"Trying {item.name} again in {duration(delay)}")
        if item.attempts >= REPORT_FILE and not item.reported:
            item.reported = True
            self.tell(item, problem=f"{plural(item.attempts, 'attempt')} failed. Still trying. {problem}")

    def collect(self, now):
        """Act on jobs that have ended."""
        lost = False
        if self.suspect:
            if self.transfer_task or self.verify_task:
                return      # still winding down
            lost = not self.session_works()
        ended = [job for job in self.queue
                 if job.status not in ("Queued", "Sending") and job.verified not in ("Waiting", "Checking")]
        if ended:
            gone = {id(job) for job in ended}
            self.queue[:] = [job for job in self.queue if id(job) not in gone]
        for job in ended:
            item = self.jobs.pop(id(job))
            if job.status != "Done":
                item.job = None
                if lost or self.cancel.is_set():
                    item.retry_at = now     # no fault of the file
                else:
                    self.try_later(item, job.error, now)
            elif job.verified == "Verified" or not job.verified:
                self.delivered(item, "SHA-256 verified" if job.verified else "")
            elif job.verified == "Mismatch":
                self.give_up(item, "A different file of this name is already on the server; both were left alone"
                             if item.existing else "The copy on the server differs from the file here, which may "
                             "have changed while it was sent; both were left alone")
            elif not item.watch.move and item.sent and item.attempts >= REPORT_FILE - 1:
                self.delivered(item, "could not be checked")
            else:
                item.job = None
                if self.session_works():
                    self.try_later(item, "Its copy on the server could not be checked", now)
                else:
                    lost, item.retry_at = True, now
        if lost:
            self.session_lost(now)
        self.suspect = False

    def poll(self, now):
        """Do what can be done now; returns seconds until there may be more."""
        starting = self.starting
        self.poll_tasks(start_next=self.connected)
        if starting and not self.starting:
            if self.managed is None:
                self.connection_failed(now)
            else:
                self.failures, self.used, self.home = 0, now, self.remote_directory
        self.collect(now)
        if self.transfer_task or self.verify_task or self.browse_task:
            self.used = now
            wait = 0.1
        elif not self.items:
            if not self.connected:
                return None
            if now - self.used >= IDLE_DISCONNECT:
                self.stop_remote()
                self.log(f"Disconnected from {self.ssh_target} until there are files to send")
                return None
            return self.used + IDLE_DISCONNECT - now
        else:
            wait = None
        due = [item for item in self.items.values() if item.job is None and item.retry_at <= now]
        due = due[:max(0, QUEUE - len(self.queue))] if self.connected else due
        if due and self.connected:
            if now - self.used > CHECK_SESSION and not self.session_works():
                self.session_lost(now)
                return 0.0
            self.used = now
            for item in due:
                self.submit(item, now)
            return 0.0
        if due and not self.starting:
            if now < self.next_try:
                return self.next_try - now
            self.connect_now(now)
            return 0.1
        if wait is not None:
            return wait
        if any(item.job is not None for item in self.items.values()):
            return 0.1
        return max(0.0, min(item.retry_at for item in self.items.values()) - now) if self.items else 0.0

    @property
    def working(self):
        """Whether anything is under way, as opposed to waiting for another try."""
        return any(item.job is not None or not item.attempts for item in self.items.values()) and not self.failures


class Service:
    def __init__(self, settings, programs, state_dir, log):
        self.log = log
        self.stopping, self.woken = threading.Event(), threading.Event()
        self.memory = Memory(state_dir / "sent.json", log)
        self.notifiers = [Notifier(channel, state_dir, log, self.woken.set) for channel in settings.channels]
        self.problems = 0
        senders = {}
        self.folders = []
        for watch in settings.watches:
            key = (watch.connection.target, watch.connection.ssh_port, watch.connection.tsunami_port)
            if key not in senders:
                senders[key] = Sender(programs, watch.connection, state_dir, log, self.memory, self.report,
                                      self.woken.set)
            self.folders.append((watch, self.open_folder(watch, senders[key]), senders[key]))
        self.senders = list(senders.values())

    def open_folder(self, watch, sender):
        def skip(name, found):
            return sender.has(watch, name) or self.memory.knows(watch, name, found)
        return Folder(watch.folder, self.log, self.woken.set, skip, settle=watch.settle, interval=watch.interval,
                      method=watch.method, recursive=watch.subfolders, hidden=watch.hidden, ignore=watch.ignore)

    def report(self, event):
        if event.problem:
            self.problems += 1
        for notifier in self.notifiers:
            notifier.add(event)

    def stop(self, *_):
        self.stopping.set()
        self.woken.set()

    def step(self):
        """One round of the loop; returns the most seconds to wait before the next."""
        now, waits = time.monotonic(), [60.0]
        for watch, folder, sender in self.folders:
            for name, path, found in folder.poll(now):
                sender.add(watch, folder, name, path, found)
            if folder.present is not None:
                self.memory.prune(watch, folder.present)
                folder.present = None
        waits += [sender.poll(now) for sender in self.senders]
        waits += [folder.due(now) for _, folder, _ in self.folders]
        busy = any(sender.working for sender in self.senders) or any(
            folder.candidates for _, folder, _ in self.folders)
        waits += [notifier.poll(busy) for notifier in self.notifiers]
        self.memory.save()
        if self.memory.dirty:
            waits.append(Memory.SAVE_EVERY)
        return min(wait for wait in waits if wait is not None)

    def finished(self):
        """For a single run: nothing left but what failed."""
        if any(folder.root and folder.candidates for _, folder, _ in self.folders):
            return False
        return not any(sender.working or sender.browse_task for sender in self.senders)

    def run(self, once=False):
        try:
            while not self.stopping.is_set():
                self.woken.clear()
                wait = self.step()
                if once and self.finished():
                    break
                if self.woken.wait(wait):
                    self.stopping.wait(0.2)     # let a burst of changes arrive together
            if once:
                for notifier in self.notifiers:
                    notifier.flush()
        finally:
            self.close()
        left = sum(len(sender.items) for sender in self.senders)
        missing = any(folder.missing for _, folder, _ in self.folders)
        if once:
            unsent = any(notifier.waiting for notifier in self.notifiers)
            return 1 if left or missing or self.problems or unsent else 0
        return 0

    def close(self):
        for _, folder, _ in self.folders:
            folder.detach()
        for sender in self.senders:
            sender.close()
        self.memory.save(force=True)
        for notifier in self.notifiers:
            notifier.close()


# ---------------------------------------------------------------------------------------------
# Running in the background


def launcher():
    """The command that starts this program."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, str(Path(__file__).resolve().parent / SERVICE)]


def systemd_quote(argument):
    return '"' + argument.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def systemd_unit(command):
    return f"""[Unit]
Description=Tsunami NG folder watcher
StartLimitIntervalSec=0

[Service]
ExecStart={" ".join(systemd_quote(part) for part in command)}
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
"""


def launchd_agent(command, state_dir):
    # Interactive means without the limits macOS puts on background jobs' network and disk use.
    return plistlib.dumps({"Label": LAUNCHD_LABEL, "ProgramArguments": command, "RunAtLoad": True,
                           "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 30,
                           "ProcessType": "Interactive", "StandardOutPath": "/dev/null",
                           "StandardErrorPath": str(state_dir / "errors.log")})


def control(*command, check=True):
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    if check and result.returncode:
        problem = os.fsdecode(result.stderr or result.stdout).strip() or f"exit status {result.returncode}"
        raise ConfigProblem(f"{' '.join(command[:3])} failed: {problem}")
    return result


def service_file():
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / f"{SERVICE}.service"


def install_service(command, state_dir):
    path = service_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        path.write_bytes(launchd_agent(command, state_dir))
        domain = f"gui/{os.getuid()}"
        control("launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}", check=False)
        for attempt in range(20):       # the old one may still be finishing
            result = control("launchctl", "bootstrap", domain, str(path), check=attempt == 19)
            if not result.returncode:
                break
            time.sleep(0.5)
        return "It is running, and starts whenever you log in."
    path.write_text(systemd_unit(command))
    control("systemctl", "--user", "daemon-reload")
    control("systemctl", "--user", "enable", f"{SERVICE}.service")
    control("systemctl", "--user", "restart", f"{SERVICE}.service")
    return ("It is running, and starts whenever you log in. To start it with the computer, and keep it running "
            "after you log out, run: loginctl enable-linger")


def uninstall_service():
    path = service_file()
    if not path.exists():
        return "It was not installed."
    if sys.platform == "darwin":
        control("launchctl", "bootout", f"gui/{os.getuid()}/{LAUNCHD_LABEL}", check=False)
        path.unlink()
    else:
        control("systemctl", "--user", "disable", "--now", f"{SERVICE}.service", check=False)
        path.unlink()
        control("systemctl", "--user", "daemon-reload", check=False)
    return "Stopped, and will not start again. Settings and the list of sent files were kept."


# ---------------------------------------------------------------------------------------------
# Commands


def open_log(state_dir, echo):
    logger = logging.getLogger(SERVICE)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    form = logging.Formatter("%(asctime)s  %(message)s", "%Y-%m-%d %H:%M:%S %z")
    handlers = [RotatingFileHandler(state_dir / "watch.log", maxBytes=2 << 20, backupCount=3, encoding="utf-8",
                                    errors="backslashreplace") if sys.version_info >= (3, 9)
                else RotatingFileHandler(state_dir / "watch.log", maxBytes=2 << 20, backupCount=3, encoding="utf-8")]
    if echo:
        handlers.append(logging.StreamHandler())
    for handler in handlers:
        handler.setFormatter(form)
        logger.addHandler(handler)

    def log(message, details=""):
        lines = [printable(message)] + ["    " + printable(line) for line in str(details).splitlines()]
        for line in lines:
            logger.info("%s", line.encode("utf-8", "backslashreplace").decode("utf-8"))
    return log


def only_one(state_dir):
    """Hold a lock while running; None if another process has it."""
    stream = open(state_dir / "watch.lock", "a+")
    try:
        lock_file(stream, wait=False)
    except OSError:
        stream.close()
        return None
    return stream


def check(settings, programs, state_dir):
    """Describe the settings and try to log in to each server; returns whether all of it works."""
    good = True
    for watch in settings.watches:
        folder = Folder(watch.folder, print, lambda: None, lambda name, found: True, method=watch.method,
                        interval=watch.interval)
        print(f"[{watch.name}] {'move' if watch.move else 'copy'} {watch.folder} to "
              f"{watch.connection.target}:{watch.remote}")
        if watch.folder.is_dir():
            events, reason = folder.choose_method()
            print(f"  Watches for changes ({reason})" if events
                  else f"  Reads the folder every {watch.interval:g} seconds ({reason})")
        else:
            print("  The folder is not there")
            good = False
    quiet = []
    memory = Memory(state_dir / "sent.json", print)
    for connection in {(w.connection.target, w.connection.ssh_port): w.connection for w in settings.watches}.values():
        sender = Sender(programs, connection, state_dir, lambda message, details="": quiet.append(message), memory,
                        lambda event: None, lambda: None)
        sender.begin_connection()
        while sender.starting:
            sender.poll_tasks(start_next=False)
            time.sleep(0.05)
        works = sender.connected
        print(f"{connection.target}: " + ("logged in" if works else quiet[-1]))
        if not works:
            good = False
            print(f"  Try it yourself, without a password: ssh -o BatchMode=yes {shlex.quote(connection.target)}")
        sender.close()
    if settings.channels:
        print(f"Reports by {', '.join(channel.name for channel in settings.channels)}; "
              f"try them with: {SERVICE} test-notify")
    else:
        print("No reports")
    return good


def example_event():
    now = time.time()
    return Event("example", "server.example.com", "holiday/beach.mov", "/srv/incoming/holiday/beach.mov",
                 734003200, now - 61.4, now, 61.4, 734003200 / 61.4, "Copied", "SHA-256 verified",
                 "this is a test, nothing was sent")


def try_channels(settings, config):
    if not settings.channels:
        raise ConfigProblem(f"There is no [email] or [apprise] section in {config}")
    good = True
    for channel in settings.channels:
        try:
            note = channel.deliver([example_event()])
            print(f"Sent by {channel.name}" + (f"; {note}" if note else ""))
        except Exception as error:      # Apprise's services raise all sorts
            good = False
            print(f"Could not send by {channel.name}: {error}")
    return good


def status(state_dir):
    lock = only_one(state_dir)
    running = lock is None
    if lock:
        lock.close()
    print("Running" if running else "Not running")
    print("Starts at login" if service_file().exists() else "Not installed to start at login")
    log = state_dir / "watch.log"
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
    except OSError:
        lines = []
    if lines:
        print(f"\nLatest from {log}:\n" + "\n".join(lines))
    return 0 if running else 3


def write_example(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise ConfigProblem(f"{path} is already there; it was not changed") from None
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(EXAMPLE)
    print(f"Wrote {path}. Fill it in, then run: {SERVICE} check")


COMMANDS = {
    "init": "write an example watch.conf to fill in",
    "check": "check the settings, and log in to each server once",
    "test-notify": "send an example report by email and Apprise, as configured",
    "run": "watch until stopped, in this terminal",
    "once": "send what is in the folders now, then exit",
    "install": "run in the background from now on, and at every login; repeat it to apply new settings",
    "uninstall": "stop running in the background",
    "status": "say whether it is running, and show the end of the log",
}


def main(argv=None):
    config_dir = Path.home() / ".config" / "tsunami-ng"
    parser = argparse.ArgumentParser(
        prog=SERVICE, description="Send new files in watched folders to servers with Tsunami NG.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="commands:\n" + "\n".join(f"  {name:<12}{text}" for name, text in COMMANDS.items()))
    parser.add_argument("command", choices=tuple(COMMANDS), metavar="command")
    parser.add_argument("--config", type=Path, default=config_dir / "watch.conf",
                        help="settings to use (default: %(default)s)")
    parser.add_argument("--state", type=Path, help="folder for the log and the list of sent files")
    add_program_options(parser)
    args = parser.parse_args(argv)
    start_debug(args, "watch")
    config = Path(os.path.abspath(args.config.expanduser()))
    state_dir = args.state or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / SERVICE
    state_dir = Path(os.path.abspath(state_dir))
    try:
        if args.command == "init":
            write_example(config)
            return 0
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.command == "status":
            return status(state_dir)
        if args.command == "uninstall":
            print(uninstall_service())
            return 0
        settings = read_settings(config, config_dir)
        if args.command == "test-notify":
            return 0 if try_channels(settings, config) else 1
        programs = find_programs(parser, args)
        if args.command == "check":
            return 0 if check(settings, programs, state_dir) else 1
        if args.command == "install":
            print(install_service(command_line(args, config, state_dir), state_dir))
            return 0
        lock = only_one(state_dir)
        if lock is None:
            raise ConfigProblem(f"{SERVICE} is already running")
        with lock:
            log = open_log(state_dir, echo=sys.stderr.isatty() or "JOURNAL_STREAM" in os.environ
                           or args.command == "once")
            service = Service(settings, programs, state_dir, log)
            # Windows has no SIGHUP.
            for number in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGHUP", None)):
                if number is not None:
                    signal.signal(number, service.stop)
            try:
                return service.run(once=args.command == "once")
            except Exception:
                logging.getLogger(SERVICE).exception("Stopped by an unexpected error")
                raise
    except (ConfigProblem, OSError) as error:
        print(f"{SERVICE}: {error}", file=sys.stderr)
        return 1


def command_line(args, config, state_dir):
    """The command to run in the background, with the options given now."""
    command = [*launcher(), "run", "--config", str(config), "--state", str(state_dir)]
    for option, value in (("--client", args.client), ("--server-binary", args.server_binary),
                          ("--remote-client-binary", args.remote_client_binary)):
        if value and not getattr(sys, "frozen", False):
            command += [option, os.path.abspath(value)]
    return command
