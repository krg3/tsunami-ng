"""Reports of the transfers tsunami-ng-watch makes: by email, as HTML with a plain-text version,
and in short form through Apprise (ntfy, Telegram, Slack, Discord, Pushover and many others)."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, getaddresses, make_msgid
import hashlib
from html import escape
import json
import logging
import os
from pathlib import Path
import smtplib
import socket
import ssl
import time

from tsunami_manager import duration, file_size, printable, transfer_rate

try:
    import apprise
except ImportError:
    apprise = None

SECURITY_PORTS = {"starttls": 587, "tls": 465, "none": 25}
REPORTS = ("all", "success", "failure")
QUIET = 20              # seconds without new transfers before a report goes out, so a batch makes one email
LONGEST_WAIT = 15 * 60  # but a report never waits longer than this while files keep coming
RETRY_DELAYS = (60, 300, 900, 3600)
MOST_ROWS = 200         # files listed in one email; the totals count them all
MOST_LINES = 10         # files listed in a short report, as services limit its length
CARDS = 3               # up to this many files get a panel each, more share a table


@dataclass(frozen=True)
class MailSettings:
    server: str
    sender: str
    recipients: tuple
    security: str = "starttls"
    port: int = 587
    username: str = ""
    password: str = ""
    ca_file: str = ""
    reports: str = "all"


@dataclass
class Event:
    """One line of a report: a file delivered, or a problem."""
    watch: str
    server: str
    name: str = ""
    destination: str = ""
    size: int = 0
    started: float = 0.0        # time.time() values; 0 when nothing was sent
    ended: float = 0.0
    elapsed: float = 0.0
    average: float = 0.0        # bytes per second
    action: str = ""            # Copied, Moved or Already there
    checked: str = ""           # what the SHA-256 check said
    note: str = ""              # compression or resuming
    problem: str = ""           # why it needs attention; empty when delivered


def addresses(text, what):
    """Parse "Name <user@host>, other@host" into (name, address) pairs; ValueError if none or malformed."""
    found = [(name, address) for name, address in getaddresses([text]) if name or address]
    if not found:
        raise ValueError(f"Enter the {what} address")
    for _, address in found:
        local, _, domain = address.rpartition("@")
        if not local or not domain or any(c.isspace() or not c.isprintable() for c in address):
            raise ValueError(f"{address or text!r} is not a valid {what} address")
    return tuple(found)


# ---------------------------------------------------------------------------------------------
# Writing a report


def clean(text):
    """Text safe in a header or body: one line, and no undecodable bytes from file names."""
    return printable(str(text)).encode("utf-8", "replace").decode("utf-8")


def plural(count, noun):
    return f"{count:,} {noun}{'s' * (count != 1)}"


def clock(timestamp, day=None):
    """Local time of day, with the date unless it is the day given."""
    if not timestamp:
        return "–"
    moment = datetime.fromtimestamp(timestamp).astimezone()
    return moment.strftime("%H:%M:%S" if moment.date() == day else "%Y-%m-%d %H:%M:%S")


def speed(bytes_per_second):
    return transfer_rate(bytes_per_second) if bytes_per_second else "–"


def took(event):
    if not event.started:
        return "–"
    return duration(event.elapsed) if event.elapsed >= 1 else "under 1 s"


def busy_seconds(events):
    """Seconds during which any of the events was transferring; small files are sent side by side."""
    total, reached = 0.0, 0.0
    for start, end in sorted((event.started, event.ended) for event in events if event.started):
        if end > reached:
            total += end - max(start, reached)
            reached = end
    return total


def summarize(events):
    delivered = [event for event in events if not event.problem]
    sent = [event for event in delivered if event.started]
    seconds = busy_seconds(sent)
    size = sum(event.size for event in sent)
    return {"delivered": delivered, "problems": [event for event in events if event.problem],
            "size": size, "seconds": seconds, "average": size / seconds if seconds > 0 else 0,
            "started": min((event.started for event in sent), default=0),
            "ended": max((event.ended for event in sent), default=0)}


def subject(totals):
    delivered, problems = totals["delivered"], totals["problems"]
    if delivered:
        first = delivered[0]
        what = first.name if len(delivered) == 1 else plural(len(delivered), "file")
        verb = "delivered" if len({event.action for event in delivered}) > 1 else first.action.lower()
        text = f"{what} {verb}" if verb != "already there" else f"{what} already on the server"
        if problems:
            text += f", {plural(len(problems), 'problem')}"
    else:
        text = (f"Problem with {problems[0].name or problems[0].server}" if len(problems) == 1
                else plural(len(problems), "problem"))
    return "Tsunami NG: " + clean(text)


INK, MUTED, LINE, SEA, MINT, PAGE = "#12312f", "#5b7573", "#dbe8e6", "#006663", "#d8fbec", "#eef5f4"
FONT = "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
BREAK = "word-break:break-word;overflow-wrap:anywhere;"


def tile(label, value, width):
    return (f'<td width="{width}%" valign="top" style="padding:14px 12px;">'
            f'<div style="{FONT}font-size:12px;color:{MUTED};">{escape(label)}</div>'
            f'<div style="{FONT}font-size:18px;font-weight:600;color:{INK};padding-top:3px;">'
            f'{escape(clean(value))}</div></td>')


def tiles(pairs, per_row=3):
    rows = [pairs[index:index + per_row] for index in range(0, len(pairs), per_row)]
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
            + "".join("<tr>" + "".join(tile(label, value, 100 // per_row) for label, value in row)
                      + "<td></td>" * (per_row - len(row)) + "</tr>" for row in rows) + "</table>")


def outcome(event):
    """What happened to a delivered file, in a few words."""
    return " · ".join(clean(part) for part in (event.action, event.checked, event.note) if part)


def card(event, day):
    return (f'<tr><td style="padding:0 24px 18px;"><table role="presentation" width="100%" cellpadding="0" '
            f'cellspacing="0" style="border:1px solid {LINE};border-radius:10px;">'
            f'<tr><td style="padding:16px 12px 12px;border-bottom:1px solid {LINE};">'
            f'<div style="{FONT}{BREAK}font-size:16px;font-weight:600;color:{INK};">{escape(clean(event.name))}</div>'
            f'<div style="{FONT}{BREAK}font-size:13px;color:{MUTED};padding-top:4px;">'
            f'{escape(clean(event.server))}:{escape(clean(event.destination))}</div>'
            f'<div style="{FONT}font-size:13px;color:{SEA};padding-top:6px;">{escape(outcome(event))}</div>'
            '</td></tr><tr><td>'
            + tiles([("Size", file_size(event.size)), ("Duration", took(event)),
                     ("Average speed", speed(event.average)), ("Started", clock(event.started, day)),
                     ("Finished", clock(event.ended, day)), ("Watch", event.watch)])
            + '</td></tr></table></td></tr>')


def table(events, day):
    """One block per file: its name across the full width, so it has room on a phone, then the figures."""
    head = (f'{FONT}font-size:12px;font-weight:600;color:{MUTED};text-align:left;padding:8px 8px 8px 0;'
            f'border-bottom:2px solid {LINE};')
    cell = f'{FONT}font-size:13px;color:{INK};padding:6px 8px 12px 0;border-bottom:1px solid {LINE};'
    rows = "".join(
        f'<tr><td colspan="5" style="{FONT}{BREAK}font-size:14px;color:{INK};padding:12px 0 0;">'
        f'<strong>{escape(clean(event.name))}</strong>'
        f'<div style="font-size:12px;color:{MUTED};padding-top:2px;">{escape(clean(event.destination))}</div>'
        f'<div style="font-size:12px;color:{SEA};padding-top:2px;">{escape(outcome(event))}</div></td></tr><tr>'
        + "".join(f'<td width="20%" valign="top" style="{cell}">{escape(clean(value))}</td>' for value in (
            file_size(event.size), took(event), speed(event.average),
            clock(event.started, day), clock(event.ended, day))) + "</tr>"
        for event in events)
    columns = "".join(f'<th width="20%" style="{head}">{name}</th>'
                      for name in ("Size", "Duration", "Avg. speed", "Started", "Finished"))
    return ('<tr><td style="padding:0 24px 18px;"><table width="100%" cellpadding="0" cellspacing="0" '
            f'style="border-collapse:collapse;"><tr>{columns}</tr>{rows}</table></td></tr>')


def problem_box(event):
    title = event.name or event.server
    return ('<tr><td style="padding:0 24px 14px;"><table role="presentation" width="100%" cellpadding="0" '
            'cellspacing="0" style="background:#fff4e8;border:1px solid #f0c9a0;border-radius:10px;"><tr>'
            f'<td style="padding:14px 16px;{FONT}{BREAK}font-size:13px;color:#6b3a0c;">'
            f'<strong style="font-size:15px;">{escape(clean(title))}</strong>'
            f'<div style="padding-top:4px;">{escape(clean(event.problem))}</div>'
            f'<div style="padding-top:4px;color:#8f6138;">{escape(clean(event.watch))} · '
            f'{escape(clock(event.ended))}</div></td></tr></table></td></tr>')


def html_report(events, host):
    totals = summarize(events)
    delivered, problems = totals["delivered"], totals["problems"]
    day = None
    moments = [moment for event in delivered for moment in (event.started, event.ended) if moment]
    days = {datetime.fromtimestamp(moment).astimezone().date() for moment in moments}
    if len(days) == 1:
        day = days.pop()
    body = []
    if delivered:
        headline = (plural(len(delivered), "file") + " delivered"
                    + (f", {plural(len(problems), 'problem')}" if problems else ""))
        when = f"{day:%A} {day.day} {day:%B %Y}" if day else ""
    else:
        headline = plural(len(problems), "problem") + (" needs" if len(problems) == 1 else " need") + " attention"
        when = ""
    if len(delivered) > 1:
        body.append('<tr><td style="padding:0 12px 14px;">' + tiles([
            ("Total size", file_size(totals["size"])), ("Transfer time", duration(totals["seconds"])),
            ("Average speed", speed(totals["average"])), ("Started", clock(totals["started"], day)),
            ("Finished", clock(totals["ended"], day))]) + "</td></tr>")
    body += [problem_box(event) for event in problems[:MOST_ROWS]]
    shown = delivered[:MOST_ROWS]
    if len(shown) > CARDS:
        body.append(table(shown, day))
    else:
        body += [card(event, day) for event in shown]
    hidden = len(delivered) - len(shown) + max(0, len(problems) - MOST_ROWS)
    if hidden:
        body.append(f'<tr><td style="padding:0 24px 18px;{FONT}font-size:13px;color:{MUTED};">'
                    f'And {hidden:,} more, listed in the log on {escape(clean(host))}.</td></tr>')
    zone = datetime.now().astimezone().strftime("%Z")
    zone = "UTC" + zone if zone[:1] in "+-" else zone
    return (
        f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
        f'content="width=device-width"><title>{escape(subject(totals))}</title></head>'
        f'<body style="margin:0;padding:0;background:{PAGE};"><table role="presentation" width="100%" '
        f'cellpadding="0" cellspacing="0" style="background:{PAGE};"><tr><td align="center" style="padding:24px 10px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="max-width:600px;background:#ffffff;border-radius:14px;">'
        f'<tr><td style="background:{SEA};border-radius:14px 14px 0 0;padding:24px;">'
        f'<div style="{FONT}font-size:14px;color:{MINT};">Tsunami NG</div>'
        f'<div style="{FONT}font-size:24px;font-weight:600;color:#ffffff;padding-top:4px;">{escape(headline)}</div>'
        + (f'<div style="{FONT}font-size:14px;color:{MINT};padding-top:4px;">{escape(when)}</div>' if when else "")
        + '</td></tr><tr><td style="height:20px;line-height:20px;font-size:0;">&nbsp;</td></tr>' + "".join(body)
        + f'<tr><td style="padding:14px 24px 20px;border-top:1px solid {LINE};{FONT}font-size:12px;color:{MUTED};">'
        f'Sent by tsunami-ng-watch on {escape(clean(host))}. Times are {escape(zone)}.</td></tr>'
        '</table></td></tr></table></body></html>')


def text_report(events, host):
    totals = summarize(events)
    delivered, problems = totals["delivered"], totals["problems"]
    lines = []
    if len(delivered) > 1:
        lines += [f"{plural(len(delivered), 'file')} delivered, {file_size(totals['size'])} in "
                  f"{duration(totals['seconds'])} ({speed(totals['average'])} average)", ""]
    for event in problems[:MOST_ROWS]:
        lines += [f"PROBLEM: {clean(event.name or event.server)}", f"  {clean(event.problem)}",
                  f"  {clean(event.watch)}, {clock(event.ended)}", ""]
    for event in delivered[:MOST_ROWS]:
        lines += [clean(event.name), f"  To:             {clean(event.server)}:{clean(event.destination)}",
                  f"  Result:         {outcome(event)}", f"  Size:           {file_size(event.size)}",
                  f"  Duration:       {took(event)}", f"  Average speed:  {speed(event.average)}",
                  f"  Started:        {clock(event.started)}", f"  Finished:       {clock(event.ended)}", ""]
    hidden = max(0, len(delivered) - MOST_ROWS) + max(0, len(problems) - MOST_ROWS)
    if hidden:
        lines += [f"And {hidden:,} more, listed in the log on {clean(host)}.", ""]
    return "\n".join(lines + [f"Sent by tsunami-ng-watch on {clean(host)}."]) + "\n"


def short_report(events):
    """A few lines for a phone notification."""
    totals = summarize(events)
    delivered, problems = totals["delivered"], totals["problems"]
    today = datetime.now().astimezone().date()
    lines = []
    if len(delivered) > 1:
        lines += [f"{plural(len(delivered), 'file')}, {file_size(totals['size'])} in {duration(totals['seconds'])} "
                  f"({speed(totals['average'])} average)", ""]
    for event in problems[:MOST_LINES]:
        lines += [f"Problem: {clean(event.name or event.server)}", clean(event.problem), ""]
    for event in delivered[:MOST_LINES]:
        lines += [clean(event.name), f"{outcome(event)}",
                  f"{file_size(event.size)}" + (f" in {took(event)}, {speed(event.average)} average"
                                                if event.started else "")]
        if event.started:
            lines += [f"{clock(event.started, today)} to {clock(event.ended, today)}"]
        lines += [""]
    hidden = max(0, len(delivered) - MOST_LINES) + max(0, len(problems) - MOST_LINES)
    if hidden:
        lines += [f"And {hidden:,} more"]
    return "\n".join(lines).strip()


def compose(settings, events, host=None):
    host = host or socket.gethostname()
    message = EmailMessage()
    (sender,) = addresses(settings.sender, "from")
    message["From"] = formataddr(sender)
    message["To"] = ", ".join(formataddr(pair) for pair in settings.recipients)
    message["Subject"] = subject(summarize(events))
    message["Date"] = format_datetime(datetime.now().astimezone())
    message["Message-ID"] = make_msgid(domain=sender[1].rpartition("@")[2])
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(text_report(events, host))
    message.add_alternative(html_report(events, host), subtype="html")
    return message


# ---------------------------------------------------------------------------------------------
# Sending it


def send(settings, message):
    """Send message; returns a note about recipients the server refused, if it took others.
    The server's certificate is always checked, and a password never goes over a plain connection."""
    context = ssl.create_default_context(cafile=settings.ca_file or None)
    if settings.security == "tls":
        connection = smtplib.SMTP_SSL(settings.server, settings.port, timeout=30, context=context)
    else:
        connection = smtplib.SMTP(settings.server, settings.port, timeout=30)
    with connection as smtp:
        if settings.security == "starttls":
            smtp.starttls(context=context)      # raises if the server does not offer it
        if settings.username:
            if settings.security == "none":
                raise ValueError("Not sending the mail password over an unencrypted connection")
            smtp.login(settings.username, settings.password)
        refused = smtp.send_message(message)
    return f"the mail server refused {', '.join(refused)}" if refused else ""


class Mail:
    """Sends reports by email."""

    def __init__(self, settings):
        self.settings, self.reports = settings, settings.reports
        self.name = f"email through {settings.server}"
        self.key = "email"

    def deliver(self, events):
        return send(self.settings, compose(self.settings, events))


class Apprise:
    """Sends short reports to one service through the Python package apprise."""

    def __init__(self, url, reports):
        if apprise is None:
            raise ValueError("the Python package apprise is not installed")
        self.reports = reports
        self.client = apprise.Apprise()
        # The address may hold a password or token, so it is never repeated in a message.
        if not self.client.add(url):
            raise ValueError(f"Apprise does not understand the {url.partition(':')[0]}: address")
        self.name = str(self.client[0].service_name or "Apprise")
        self.key = "apprise-" + hashlib.sha256(url.encode()).hexdigest()[:12]

    def deliver(self, events):
        totals = summarize(events)
        kind = (apprise.NotifyType.SUCCESS if not totals["problems"]
                else apprise.NotifyType.WARNING if totals["delivered"] else apprise.NotifyType.FAILURE)
        with apprise.LogCapture(level=logging.WARNING) as output:
            if not self.client.notify(title=subject(totals), body=short_report(events), notify_type=kind,
                                      body_format=apprise.NotifyFormat.TEXT, interpret_escapes=False):
                lines = output.getvalue().strip().splitlines()
                raise OSError(lines[-1] if lines else "it was not accepted")
        return ""


class Notifier:
    """Collects events for one channel and sends them in groups. Events not yet sent are kept in
    a file, so neither a restart nor an unreachable service loses them."""

    def __init__(self, channel, state_dir, log, wake=lambda: None):
        self.channel, self.path = channel, Path(state_dir) / f"{channel.key}.json"
        self.log, self.wake = log, wake
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.task, self.sending, self.failures = None, 0, 0
        self.retry_at = self.newest = self.oldest = 0.0
        try:
            self.events = [Event(**item) for item in json.loads(self.path.read_text())]
        except (OSError, ValueError, TypeError):
            self.events = []

    def add(self, event):
        if self.channel.reports == ("failure" if not event.problem else "success"):
            return
        now = time.monotonic()
        if len(self.events) == self.sending:
            self.oldest = now
        self.newest = now
        self.events.append(event)
        self.save()

    def save(self):
        try:
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps([asdict(event) for event in self.events]))
            os.replace(temporary, self.path)
        except OSError as error:
            self.log(f"Could not save the reports still to be sent: {error}")

    @property
    def waiting(self):
        return bool(self.events)

    def poll(self, busy=False):
        """Send what is due. Returns seconds until it needs calling again, or None."""
        if self.task and self.task.done():
            self.finish()
        if self.task or not self.events:
            return None
        now = time.monotonic()
        due = self.oldest + LONGEST_WAIT if busy else min(self.newest + QUIET, self.oldest + LONGEST_WAIT)
        due = max(due, self.retry_at)
        if now < due:
            return due - now
        self.start()
        return None

    def start(self):
        batch = self.events[:]
        self.sending = len(batch)
        self.task = self.worker.submit(self.channel.deliver, batch)
        self.task.add_done_callback(lambda task: self.wake())

    def finish(self):
        task, self.task = self.task, None
        count, self.sending = self.sending, 0
        try:
            note = task.result()
        except Exception as error:      # Apprise's services raise all sorts; none may stop the transfers
            delay = RETRY_DELAYS[min(self.failures, len(RETRY_DELAYS) - 1)]
            self.failures += 1
            self.retry_at = time.monotonic() + delay
            self.log(f"Could not send a report by {self.channel.name}: {error}; "
                     f"trying again in {duration(delay)}")
            return False
        self.failures, self.retry_at = 0, 0.0
        del self.events[:count]
        self.oldest = time.monotonic()
        self.save()
        self.log(f"Sent a report of {plural(count, 'item')} by {self.channel.name}" + (f"; {note}" if note else ""))
        return True

    def flush(self):
        """Send everything now and wait for it, as when running once."""
        if self.task:
            self.task.exception()
            self.finish()
        if self.events:
            self.start()
            self.task.exception()
            return self.finish()
        return True

    def close(self):
        """Events not yet mailed stay in the file for the next run."""
        self.worker.shutdown(wait=True)
        if self.task:
            self.finish()
