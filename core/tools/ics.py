"""Read .ics calendar files (RFC 5545), just as much as CORE needs.

Canvas's calendar feed (Calendar → Calendar Feed) is an .ics file of due
dates. It's the fallback for when the uni has turned off access tokens.
Each event looks like this:

    BEGIN:VEVENT
    DTSTART:20261205T125900Z
    SUMMARY:Assignment 2 [ENGG1001 Engineering Design]
    URL;VALUE=URI:https://canvas.../courses/1/assignments/2
    END:VEVENT

Long lines are "folded": they continue on the next line, which starts with
a space. Commas, semicolons and newlines in values are escaped with "\\".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class Event:
    summary: str
    start: datetime  # always has a time zone
    url: str = ""
    all_day: bool = False  # DTSTART was a date: `start` is midnight that day


def parse_events(text: str, tz: tzinfo) -> list[Event]:
    """Every VEVENT with a SUMMARY and DTSTART. `tz` is for times without a zone."""
    events: list[Event] = []
    props: dict[str, tuple[dict[str, str], str]] | None = None
    for line in unfold(text):
        name, params, value = split_property(line)
        if name == "BEGIN" and value == "VEVENT":
            props = {}
        elif name == "END" and value == "VEVENT" and props is not None:
            if "SUMMARY" in props and "DTSTART" in props:
                start, all_day = parse_when(*props["DTSTART"], tz)
                url = props.get("URL", ({}, ""))[1]
                events.append(Event(unescape(props["SUMMARY"][1]), start, url, all_day))
            props = None
        elif props is not None and name:
            props.setdefault(name, (params, value))  # first one wins
    return events


def unfold(text: str) -> list[str]:
    """Join folded lines back together."""
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def split_property(line: str) -> tuple[str, dict[str, str], str]:
    """'DTSTART;TZID=Australia/Sydney:20261205T235900' → (name, params, value)."""
    # The value starts at the first ":" that isn't inside a quoted parameter.
    m = re.match(r'^((?:[^:"]|"[^"]*")*):(.*)$', line)
    if not m:
        return "", {}, ""
    head, value = m.groups()
    name, *raw_params = head.split(";")
    params = {}
    for p in raw_params:
        key, _, val = p.partition("=")
        params[key.upper()] = val.strip('"')
    return name.upper(), params, value


def parse_when(params: dict[str, str], value: str, tz: tzinfo) -> tuple[datetime, bool]:
    """A DTSTART value → (an aware datetime, whether it's a whole day)."""
    if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", value):
        day = date(int(value[:4]), int(value[4:6]), int(value[6:8]))
        return datetime.combine(day, time(), tz), True
    stamp = datetime.strptime(value.rstrip("Z"), "%Y%m%dT%H%M%S")
    if value.endswith("Z"):
        return stamp.replace(tzinfo=UTC), False
    try:
        zone: tzinfo = ZoneInfo(params["TZID"]) if "TZID" in params else tz
    except (ZoneInfoNotFoundError, ValueError):
        zone = tz  # a Windows-style zone name, say: assume local
    return stamp.replace(tzinfo=zone), False


def unescape(value: str) -> str:
    return re.sub(r"\\([\\,;nN])", lambda m: "\n" if m[1] in "nN" else m[1], value)
