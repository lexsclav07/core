"""Canvas LMS: what's due, and course announcements (CLAUDE.md: Integrations).

Two ways in, both kept in GNOME Keyring (core/secrets.py), never in files:
  * a personal access token (Canvas → Account → Settings → New Access Token),
    for the REST API: due dates with submitted/not, plus announcements
  * the calendar feed URL (Calendar → Calendar Feed), if the uni has turned
    tokens off: due dates only. Anyone with that URL can read the calendar,
    so it's a secret too.

Everything is fetched in one go (two weeks back, two months ahead) and kept
in ~/.local/share/core/canvas.db, so /due, the welcome box and the model's
tools all read the same copy, and Canvas is asked at most every 30 minutes.

Canvas text (titles, announcements) is written by other people, so the
tools mark it untrusted (CLAUDE.md safety rule 6).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from core import secrets
from core.tools.ics import parse_events
from core.tools.registry import Tool, ToolContext, ToolResult, tool

TZ = ZoneInfo("Australia/Sydney")  # UoN: every time CORE shows is AEST/AEDT
MAX_AGE = timedelta(minutes=30)  # don't ask Canvas more often than this
BACK, AHEAD = timedelta(days=14), timedelta(days=60)  # what's fetched
MAX_PAGES = 10
TOKEN, FEED = "canvas-token", "canvas-feed"  # names in GNOME Keyring
NOT_CONNECTED = (
    "Canvas isn't connected yet. Tell Lex to type /due to connect it (they paste "
    "an access token, which CORE keeps in GNOME Keyring)."
)


class CanvasError(Exception):
    def __init__(self, message: str, bad_credential: bool = False) -> None:
        super().__init__(message)
        self.bad_credential = bad_credential  # forget it, so /due asks again


@dataclass(frozen=True)
class Due:
    title: str
    course: str  # e.g. "ENGG1001"
    due: datetime  # in TZ
    url: str = ""
    kind: str = "assignment"  # assignment, quiz, discussion, event, note
    submitted: bool | None = None  # None: nothing to hand in, or unknown (feed)


@dataclass(frozen=True)
class Announcement:
    title: str
    course: str
    posted: datetime
    text: str  # plain text, HTML taken out
    url: str = ""


@dataclass(frozen=True)
class Snapshot:
    """Everything fetched from Canvas at one time."""

    updated: datetime
    source: str  # "token" or "feed"
    due: list[Due] = field(default_factory=list)
    announcements: list[Announcement] = field(default_factory=list)


# Fetching -------------------------------------------------------------------


async def fetch_api(client: httpx.AsyncClient, base: str, token: str, now: datetime) -> Snapshot:
    """Due dates and announcements through the REST API."""
    headers = {"Authorization": f"Bearer {token}"}
    courses = await _get_all(client, base, "/api/v1/courses", headers,
                             [("enrollment_state", "active")])  # fmt: skip
    codes = {c["id"]: short_course(c.get("course_code") or c.get("name") or "")
             for c in courses if "id" in c}  # fmt: skip
    window = [("start_date", (now - BACK).isoformat()), ("end_date", (now + AHEAD).isoformat())]
    items = await _get_all(client, base, "/api/v1/planner/items", headers, window)
    due = [d for item in items if (d := _planner_due(item, codes, base))]
    announcements: list[Announcement] = []
    if codes:
        params = [("context_codes[]", f"course_{i}") for i in codes]
        params += [("start_date", (now - BACK).isoformat()), ("end_date", now.isoformat())]
        posts = await _get_all(client, base, "/api/v1/announcements", headers, params)
        announcements = [_announcement(p, codes) for p in posts if p.get("posted_at")]
    due.sort(key=lambda d: d.due)
    announcements.sort(key=lambda a: a.posted, reverse=True)
    return Snapshot(now, "token", due, announcements)


async def fetch_feed(client: httpx.AsyncClient, url: str, now: datetime) -> Snapshot:
    """Due dates from the calendar feed: no submitted/not, no announcements."""
    try:
        resp = await client.get(url.replace("webcal://", "https://", 1))
    except httpx.HTTPError as e:
        raise CanvasError(f"can't reach the Canvas calendar feed ({type(e).__name__})") from e
    if resp.status_code in (401, 403, 404):
        raise CanvasError("Canvas didn't recognise that calendar feed URL", bad_credential=True)
    if resp.status_code != 200 or "BEGIN:VCALENDAR" not in resp.text:
        raise CanvasError(f"the calendar feed gave HTTP {resp.status_code}, not a calendar")
    due = []
    for event in parse_events(resp.text, TZ):
        start = event.start.astimezone(TZ)
        if now - BACK <= start <= now + AHEAD:
            # Canvas writes "Assignment 2 [ENGG1001 Engineering Design]"
            m = re.fullmatch(r"(.*?)\s*\[([^\]]+)\]", event.summary)
            title, course = (m[1], short_course(m[2])) if m else (event.summary, "")
            kind = "assignment" if "assignment" in event.url else "event"
            due.append(Due(title, course, start, event.url, kind))
    due.sort(key=lambda d: d.due)
    return Snapshot(now, "feed", due)


async def _get_all(
    client: httpx.AsyncClient,
    base: str,
    path: str,
    headers: dict[str, str],
    params: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Every page of a list. Canvas gives the next page in the Link header."""
    url: str | None = base + path
    query: httpx.QueryParams | None = httpx.QueryParams([*params, ("per_page", "100")])
    found: list[dict[str, Any]] = []
    for _ in range(MAX_PAGES):
        if url is None:
            break
        try:
            resp = await client.get(url, params=query, headers=headers)
        except httpx.HTTPError as e:
            raise CanvasError(f"can't reach Canvas at {base} ({type(e).__name__}): check "
                              "[canvas] url in config.toml") from e  # fmt: skip
        if resp.status_code == 401:
            raise CanvasError("Canvas didn't accept the access token (it may have expired "
                              "or been deleted)", bad_credential=True)  # fmt: skip
        if resp.status_code != 200:
            raise CanvasError(f"Canvas gave HTTP {resp.status_code} for {path}")
        page = resp.json()
        found += page if isinstance(page, list) else []
        url, query = resp.links.get("next", {}).get("url"), None
        if url and not url.startswith(base + "/"):
            break  # never send the token to another site
    return found


def _planner_due(item: dict[str, Any], codes: dict[int, str], base: str) -> Due | None:
    kind = str(item.get("plannable_type", ""))
    if kind in ("announcement", "wiki_page") or not item.get("plannable_date"):
        return None
    sub = item.get("submissions")
    submitted = bool(sub.get("submitted") or sub.get("excused")) if isinstance(sub, dict) else None
    course = codes.get(item.get("course_id") or -1) or short_course(item.get("context_name") or "")
    url = str(item.get("html_url") or "")
    return Due(
        title=str((item.get("plannable") or {}).get("title") or "(untitled)"),
        course=course,
        due=datetime.fromisoformat(item["plannable_date"]).astimezone(TZ),
        url=base + url if url.startswith("/") else url,
        kind={
            "discussion_topic": "discussion",
            "calendar_event": "event",
            "planner_note": "note",
        }.get(kind, kind),  # fmt: skip
        submitted=submitted,
    )


def _announcement(post: dict[str, Any], codes: dict[int, str]) -> Announcement:
    course_id = str(post.get("context_code", "")).removeprefix("course_")
    return Announcement(
        title=str(post.get("title") or "(untitled)"),
        course=codes.get(int(course_id), "") if course_id.isdigit() else "",
        posted=datetime.fromisoformat(post["posted_at"]).astimezone(TZ),
        text=plain_text(str(post.get("message") or "")),
        url=str(post.get("html_url") or ""),
    )


def short_course(name: str) -> str:
    """'ENGG1001_2026_S2 Engineering Design' → 'ENGG1001' (UoN codes)."""
    m = re.search(r"\b([A-Z]{4}\d{4})", name)
    return m[1] if m else name.strip()[:24]


class _TextOnly(HTMLParser):
    BREAKS = {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "tr"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.BREAKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def plain_text(html: str) -> str:
    """Announcement HTML → readable text, one blank line between paragraphs."""
    parser = _TextOnly()
    parser.feed(html)
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# The cache ------------------------------------------------------------------


def cache_path() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "core" / "canvas.db"


class CanvasCache:
    """The latest Snapshot, as JSON in one SQLite row."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or cache_path()

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS snapshot "
                       "(id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL)")  # fmt: skip
            yield db

    def save(self, snap: Snapshot) -> None:
        data = json.dumps(asdict(snap), default=datetime.isoformat)
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO snapshot (id, data) VALUES (1, ?)", (data,))

    def load(self) -> Snapshot | None:
        with self._db() as db:
            row = db.execute("SELECT data FROM snapshot WHERE id = 1").fetchone()
        if row is None:
            return None
        d = json.loads(row[0])
        return Snapshot(
            updated=datetime.fromisoformat(d["updated"]),
            source=d["source"],
            due=[Due(**{**x, "due": datetime.fromisoformat(x["due"])}) for x in d["due"]],
            announcements=[
                Announcement(**{**a, "posted": datetime.fromisoformat(a["posted"])})
                for a in d["announcements"]
            ],  # fmt: skip
        )

    def clear(self) -> None:
        with self._db() as db:
            db.execute("DELETE FROM snapshot")


# The service the TUI and tools share -----------------------------------------


class Canvas:
    def __init__(
        self,
        url: str,
        cache: CanvasCache | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.cache = cache or CanvasCache()
        self.transport = transport  # tests swap in a fake Canvas
        self._lock = asyncio.Lock()  # /due and the welcome box at once: one fetch

    async def credential(self) -> tuple[str, str] | None:
        """("token" or "feed", the secret), or None if Canvas isn't connected.

        GNOME Keyring is asked in a thread: it's a blocking D-Bus call.
        """
        for kind, name in (("token", TOKEN), ("feed", FEED)):
            if value := await asyncio.to_thread(secrets.get, name):
                return kind, value
        return None

    async def connect(self, pasted: str) -> str:
        """Keep a pasted token or feed URL in the keyring. Returns which it was."""
        pasted = pasted.strip()
        is_feed = pasted.startswith(("https://", "http://", "webcal://"))
        keep, drop = (FEED, TOKEN) if is_feed else (TOKEN, FEED)
        await asyncio.to_thread(secrets.put, keep, pasted)
        await asyncio.to_thread(secrets.delete, drop)
        self.cache.clear()  # the old one's data
        return "feed" if is_feed else "token"

    async def disconnect(self) -> None:
        for name in (TOKEN, FEED):
            await asyncio.to_thread(secrets.delete, name)
        self.cache.clear()

    def cached(self) -> Snapshot | None:
        try:
            return self.cache.load()
        except (sqlite3.Error, KeyError, ValueError, TypeError):
            return None  # a damaged cache is just fetched again

    async def refresh(self, force: bool = False) -> Snapshot:
        """The latest snapshot: the cached one unless it's 30+ minutes old."""
        async with self._lock:
            snap = self.cached()
            now = datetime.now(TZ)
            if snap and not force and now - snap.updated < MAX_AGE:
                return snap
            credential = await self.credential()
            if credential is None:
                raise CanvasError(NOT_CONNECTED)
            kind, secret = credential
            async with httpx.AsyncClient(transport=self.transport, timeout=20) as client:
                if kind == "token":
                    snap = await fetch_api(client, self.url, secret, now)
                else:
                    snap = await fetch_feed(client, secret, now)
            self.cache.save(snap)
            return snap


# Text for the model -----------------------------------------------------------


def day(moment: datetime) -> str:
    """'Fri 5 Dec'"""
    t = moment.astimezone(TZ)
    return f"{t:%a} {t.day} {t:%b}"


def clock(moment: datetime) -> str:
    """'11:59 pm'"""
    t = moment.astimezone(TZ)
    return f"{t.hour % 12 or 12}:{t:%M} {'am' if t.hour < 12 else 'pm'}"


def when(moment: datetime) -> str:
    """'Fri 5 Dec 11:59 pm', in Sydney time."""
    return f"{day(moment)} {clock(moment)}"


def relative(moment: datetime, now: datetime) -> str:
    """'in 3 h', 'tomorrow', 'in 4 days', '20 min ago', '2 days ago'."""
    seconds = (moment - now).total_seconds()
    days = (moment.astimezone(TZ).date() - now.astimezone(TZ).date()).days
    if abs(seconds) < 60:
        return "just now"
    if seconds < 0:
        ago = -seconds
        if ago < 3600:
            return f"{ago / 60:.0f} min ago"
        return f"{ago / 3600:.0f} h ago" if ago < 86400 else f"{-days} day{'s' * (days != -1)} ago"
    if seconds < 3600:
        return f"in {seconds / 60:.0f} min"
    if seconds < 12 * 3600 or days == 0:
        return f"in {seconds / 3600:.0f} h"
    return "tomorrow" if days == 1 else f"in {days} days"


def upcoming(snap: Snapshot, now: datetime, days: int) -> tuple[list[Due], list[Due]]:
    """(overdue and not handed in, due in the next `days` days)."""
    overdue = [d for d in snap.due if d.submitted is False and d.due < now]
    soon = [d for d in snap.due if now <= d.due <= now + timedelta(days=days)]
    return overdue, soon


def due_report(snap: Snapshot, now: datetime, days: int) -> str:
    overdue, soon = upcoming(snap, now, days)
    lines = [f"Canvas (checked {relative(snap.updated, now)}). Sydney time; now is {when(now)}."]
    if snap.source == "feed":
        lines.append("From the calendar feed: CORE can't see what's been submitted.")

    def line(d: Due) -> str:
        state = {True: " · submitted", False: " · not submitted", None: ""}[d.submitted]
        due = f"was due {when(d.due)}" if d.due < now else f"due {when(d.due)}"
        return (f"- {d.course} · {d.title} ({d.kind}) · {due} ({relative(d.due, now)})"
                f"{state} · {d.url}")  # fmt: skip

    if overdue:
        lines += ["Overdue:", *map(line, overdue)]
    lines += (
        [f"Due in the next {days} days:", *map(line, soon)]
        if soon
        else [f"Nothing is due in the next {days} days."]
    )
    return "\n".join(lines)


def announcements_report(snap: Snapshot, now: datetime, days: int) -> str:
    if snap.source == "feed":
        return (
            "Canvas is connected through the calendar feed, which has no announcements. "
            "With an access token instead (Lex types /due to connect), CORE can read them."
        )
    recent = [a for a in snap.announcements if a.posted >= now - timedelta(days=days)]
    if not recent:
        return f"No Canvas announcements in the last {days} days."
    parts = [f"Canvas announcements from the last {days} days, newest first:"]
    for a in recent[:10]:
        text = a.text if len(a.text) <= 700 else a.text[:700] + "…"
        parts.append(f"## {a.course} · {a.title} ({when(a.posted)})\n{text}\n{a.url}")
    return "\n\n".join(parts)


def canvas_tools(canvas: Canvas) -> list[Tool]:
    """The model's Canvas tools, using CORE's one Canvas connection."""

    async def snapshot() -> Snapshot | str:
        try:
            return await canvas.refresh()
        except (CanvasError, secrets.SecretsError) as e:
            return str(e) if str(e) == NOT_CONNECTED else f"Couldn't check Canvas: {e}."

    @tool
    async def canvas_due(ctx: ToolContext, days: int = 7) -> ToolResult:
        """List Lex's Canvas assignments, quizzes and events due soon, and anything
        overdue that isn't submitted. Use it for "what's due this week?".

        Args:
            days: How many days ahead to look, from 1 to 60 (7 is a week).
        """
        snap = await snapshot()
        if isinstance(snap, str):
            return ToolResult(snap)
        report = due_report(snap, datetime.now(TZ), max(1, min(days, 60)))
        return ToolResult(report, untrusted=True)  # titles are written by others

    @tool
    async def canvas_announcements(ctx: ToolContext, days: int = 7) -> ToolResult:
        """Read recent announcements from Lex's Canvas courses, newest first.

        Args:
            days: How many days back to look, from 1 to 14.
        """
        snap = await snapshot()
        if isinstance(snap, str):
            return ToolResult(snap)
        report = announcements_report(snap, datetime.now(TZ), max(1, min(days, 14)))
        return ToolResult(report, untrusted=True)

    return [canvas_due, canvas_announcements]
