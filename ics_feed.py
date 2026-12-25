"""Parse an iCalendar feed into the event dicts the planner's sync expects.

Handles what real rehearsal feeds contain: recurring events with exceptions and
moved occurrences, canceled events, time zones, DURATION, and reminders.
"""
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

DEFAULT_TZ = "America/New_York"
DEFAULT_SPAN = timedelta(days=366)
MAX_OCCURRENCES = 5000

# Outlook feeds use Windows zone names.
WINDOWS_ZONES = {
    "eastern standard time": "America/New_York",
    "central standard time": "America/Chicago",
    "mountain standard time": "America/Denver",
    "pacific standard time": "America/Los_Angeles",
    "gmt standard time": "Europe/London",
    "utc": "UTC",
}

_ESCAPES = {"n": "\n", "N": "\n"}
_DURATION = re.compile(
    r"^([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$", re.I
)


def _unescape(value):
    return re.sub(r"\\(.)", lambda m: _ESCAPES.get(m.group(1), m.group(1)), value)


def _zone(name):
    name = (name or "").strip().strip('"')
    try:
        return ZoneInfo(WINDOWS_ZONES.get(name.lower(), name)) if name else None
    except (KeyError, ValueError, OSError):
        return None


def _split_line(line):
    """Split NAME;PARAM=VALUE:value, ignoring colons and semicolons in quotes."""
    parts, buf, quoted = [], "", False
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            parts.append(buf)
            params = {}
            for part in parts[1:]:
                key, _, val = part.partition("=")
                params[key.upper()] = val
            return parts[0].upper(), params, line[i + 1:]
        elif ch == ";" and not quoted:
            parts.append(buf)
            buf = ""
            continue
        else:
            buf += ch
    return None


def _read(text):
    """Return (calendar time zone name, list of raw VEVENT property dicts)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n[ \t]", "", text)
    cal_tz, events, current, nested = "", [], None, 0
    for line in text.split("\n"):
        marker = line.strip().upper()
        if marker == "BEGIN:VEVENT":
            current, nested = {}, 0
        elif marker == "END:VEVENT":
            if current:
                events.append(current)
            current = None
        elif current is not None and marker.startswith("BEGIN:"):
            nested += 1  # VALARM etc. has its own DESCRIPTION
        elif current is not None and marker.startswith("END:"):
            nested -= 1
        elif not nested:
            prop = _split_line(line)
            if not prop:
                continue
            name, params, value = prop
            if current is not None:
                current.setdefault(name, []).append((params, value))
            elif name == "X-WR-TIMEZONE":
                cal_tz = value.strip()
    return cal_tz, events


def calendar_name(text):
    """The feed's display name (X-WR-CALNAME), or an empty string."""
    match = re.search(r"^X-WR-CALNAME[^:\n]*:(.*)$", re.sub(r"\r?\n[ \t]", "", text), re.M | re.I)
    return _unescape(match.group(1)).strip() if match else ""


def _parse_time(params, value):
    """Return a datetime (aware, or naive for floating times), or None if all-day."""
    value = value.strip()
    if params.get("VALUE", "").upper() == "DATE" or "T" not in value:
        return None
    utc = value.upper().endswith("Z")
    try:
        parsed = datetime.strptime(value.rstrip("Zz")[:15].ljust(15, "0"), "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc if utc else _zone(params.get("TZID")))


def _parse_duration(value):
    match = _DURATION.match(value.strip())
    if not match or match.group(1) == "-":
        return None
    weeks, days, hours, minutes, seconds = (int(g or 0) for g in match.groups()[1:])
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


def _parse_bound(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _stamp(moment):
    if moment.tzinfo is None:
        return moment.strftime("%Y-%m-%dT%H:%M:%S")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Event:
    def __init__(self, raw, floating_zone):
        self.raw = raw
        self.floating_zone = floating_zone
        self.uid = self.text("UID")
        self.start = self.time("DTSTART")
        self.end = self.time("DTEND")
        if self.start and not self.end and "DURATION" in raw:
            duration = _parse_duration(raw["DURATION"][0][1])
            self.end = self.start + duration if duration else None
        self.end = self.end or self.start
        self.recurrence_id = self.time("RECURRENCE-ID")
        self.cancelled = self.text("STATUS").upper() == "CANCELLED"

    def text(self, name):
        return _unescape(self.raw[name][0][1]).strip() if name in self.raw else ""

    def time(self, name):
        return _parse_time(*self.raw[name][0]) if name in self.raw else None

    def times(self, name):
        found = [
            _parse_time(params, value)
            for params, values in self.raw.get(name, [])
            for value in values.split(",")
        ]
        return [moment for moment in found if moment]

    def instant(self, moment):
        """Absolute time, for comparing and identifying occurrences."""
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=self.floating_zone)
        return moment.astimezone(timezone.utc)

    def length(self):
        return max(self.instant(self.end) - self.instant(self.start), timedelta(0))

    def as_dict(self, event_id, start, end):
        return {
            "id": event_id,
            "summary": self.text("SUMMARY"),
            "location": self.text("LOCATION"),
            "description": self.text("DESCRIPTION"),
            "start": {"dateTime": _stamp(start)},
            "end": {"dateTime": _stamp(end)},
        }

    def _rule(self):
        """RRULE with UNTIL in the event's own wall-clock time, as dateutil needs."""
        def local_until(match):
            value = match.group(1)
            if "T" not in value.upper():
                return "UNTIL=" + value + "T235959"
            until = _parse_time({}, value)
            if until and until.tzinfo:
                until = until.astimezone(self.start.tzinfo or self.floating_zone)
            return "UNTIL=" + until.strftime("%Y%m%dT%H%M%S") if until else match.group(0)

        return re.sub(r"UNTIL=([^;]+)", local_until, self.raw["RRULE"][0][1].strip(), flags=re.I)

    def occurrences(self, win_start, win_end):
        """Yield start times that may fall in the window, keeping wall-clock time over DST."""
        if "RRULE" in self.raw:
            zone = self.start.tzinfo or self.floating_zone
            naive_start = self.start.replace(tzinfo=None)
            last = win_end or self.instant(self.start) + DEFAULT_SPAN
            last = last.astimezone(zone).replace(tzinfo=None)
            first = naive_start
            if win_start:
                first = max(first, win_start.astimezone(zone).replace(tzinfo=None))
            rule = rrulestr(self._rule(), dtstart=naive_start)
            for count, moment in enumerate(rule.xafter(first, inc=True)):
                if moment > last or count >= MAX_OCCURRENCES:
                    break
                yield moment.replace(tzinfo=self.start.tzinfo)
        else:
            yield self.start
        yield from self.times("RDATE")


def parse_feed(text, start=None, end=None):
    """Return events starting in [start, end), both optional ISO timestamps."""
    cal_tz, raw_events = _read(text)
    floating_zone = _zone(cal_tz) or ZoneInfo(DEFAULT_TZ)
    win_start, win_end = _parse_bound(start), _parse_bound(end)

    def in_window(instant):
        return (not win_start or instant >= win_start) and (not win_end or instant < win_end)

    events = [event for event in (_Event(raw, floating_zone) for raw in raw_events) if event.start]
    # Occurrences that were moved or canceled individually replace the series' own.
    overridden = {
        (event.uid, event.instant(event.recurrence_id)) for event in events if event.recurrence_id
    }

    results = []
    for event in events:
        if event.cancelled:
            continue
        uid = event.uid or _stamp(event.start)

        if event.recurrence_id or not ("RRULE" in event.raw or "RDATE" in event.raw):
            if in_window(event.instant(event.start)):
                original = event.recurrence_id
                event_id = f"{uid}|{_stamp(event.instant(original))}" if original else uid
                results.append(event.as_dict(event_id, event.start, event.end))
            continue

        skipped = {event.instant(moment) for moment in event.times("EXDATE")}
        length = event.length()
        for moment in event.occurrences(win_start, win_end):
            instant = event.instant(moment)
            if instant in skipped or (event.uid, instant) in overridden or not in_window(instant):
                continue
            skipped.add(instant)  # an RDATE can repeat a rule date
            finish = moment + length if moment.tzinfo is None else instant + length
            results.append(event.as_dict(f"{uid}|{_stamp(instant)}", moment, finish))
    return results
