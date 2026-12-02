"""Desktop notifications, kept so "what did I miss?" works (CLAUDE.md: Integrations).

GNOME forgets a notification once it's dismissed. CORE listens on the
session D-Bus as a *monitor*: it sees each Notify call on its way to GNOME
Shell, and keeps a copy in ~/.local/share/core/notifications.db for
[notifications] keep_days. A monitor connection can't send anything, so
CORE can't change or answer notifications this way, only read them.

Discord is read-only and works the same way: its desktop notifications are
exactly Lex's mentions and DMs, so "what did I miss on Discord?" is these
notifications, summarised. CORE never logs in as Lex or touches Discord's
API (a "self-bot"), which breaks Discord's ToS and can get the account banned.

Notifications are written by other people, so the tool marks them untrusted
(CLAUDE.md safety rule 6).
"""

from __future__ import annotations

import html
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from dbus_fast import BusType, Message, MessageType, Variant
from dbus_fast.aio import MessageBus

from core.tools.registry import Tool, ToolContext, ToolResult, tool

# Notify calls as they go to the notification server: the freedesktop API
# (most apps, Discord included) and GTK's (GNOME apps).
RULES = [
    "type='method_call',interface='org.freedesktop.Notifications',member='Notify'",
    "type='method_call',interface='org.gtk.Notifications',member='AddNotification'",
]
DISCORD_APPS = ("discord", "vesktop", "webcord", "legcord", "armcord", "equibop")
IGNORED_APPS = {"core"}  # CORE's own (notify-send --app-name=CORE)
MAX_NOTES, MAX_BODY = 150, 300  # what the model gets at most


class NotifyError(Exception):
    """Couldn't listen on the session bus. The message says why."""


@dataclass(frozen=True)
class Note:
    time: datetime
    app: str
    title: str
    body: str


def parse(message: Message, now: datetime) -> Note | None:
    """A Notify call seen on the bus → a Note (None if it's something else)."""
    if message.message_type != MessageType.METHOD_CALL:
        return None
    if message.member == "Notify" and message.signature == "susssasa{sv}i":
        app, _, _, title, body = message.body[:5]
    elif message.member == "AddNotification" and message.signature == "ssa{sv}":
        app, _, data = message.body
        title, body = (_text(data.get(key)) for key in ("title", "body"))
    else:
        return None
    if str(app).lower() in IGNORED_APPS:
        return None
    return Note(now, str(app), str(title), plain(str(body)))


def _text(value: object) -> str:
    return str(value.value) if isinstance(value, Variant) else ""


def plain(body: str) -> str:
    """Notification bodies may have a little markup: <b>, <i>, <a href=…>."""
    return html.unescape(re.sub(r"<[^>]+>", "", body)).strip()


def is_app(note_app: str, wanted: str) -> bool:
    """'discord' matches Discord and the other Discord apps (Vesktop, …)."""
    name, wanted = note_app.lower(), wanted.lower().strip()
    if wanted == "discord":
        return any(d in name for d in DISCORD_APPS)
    return wanted in name


# Keeping them ---------------------------------------------------------------


def notes_path() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "core" / "notifications.db"


class NoteStore:
    def __init__(self, path: Path | None = None, keep_days: float = 7) -> None:
        self.path = path or notes_path()
        self.keep = timedelta(days=keep_days)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, "
                       "time TEXT NOT NULL, app TEXT, title TEXT, body TEXT)")  # fmt: skip
            yield db

    def add(self, note: Note) -> None:
        """Keep one, and drop any older than keep_days."""
        with self._db() as db:
            db.execute("INSERT INTO notes (time, app, title, body) VALUES (?, ?, ?, ?)",
                       (note.time.isoformat(), note.app, note.title, note.body))  # fmt: skip
            db.execute("DELETE FROM notes WHERE time < ?", ((note.time - self.keep).isoformat(),))

    def since(self, start: datetime, app: str = "") -> list[Note]:
        """Oldest first."""
        with self._db() as db:
            rows = db.execute("SELECT time, app, title, body FROM notes WHERE time >= ? "
                              "ORDER BY time, id", (start.isoformat(),)).fetchall()  # fmt: skip
        notes = [
            Note(datetime.fromisoformat(t), a or "", ti or "", b or "") for t, a, ti, b in rows
        ]
        return [n for n in notes if not app or is_app(n.app, app)]


# Listening --------------------------------------------------------------------


async def watch(store: NoteStore, ready: Callable[[], None] = lambda: None) -> None:
    """Keep every notification until cancelled (or the bus goes away)."""
    try:
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
    except Exception as e:  # no session bus: over plain SSH without linger, in CI…
        raise NotifyError(f"no session D-Bus ({e or type(e).__name__})") from e
    try:
        reply = await bus.call(Message(
            destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus.Monitoring", member="BecomeMonitor",
            signature="asu", body=[RULES, 0],
        ))  # fmt: skip
        if reply is None or reply.message_type == MessageType.ERROR:
            why = reply.body[0] if reply and reply.body else "no answer"
            raise NotifyError(f"D-Bus wouldn't let CORE listen ({why})")

        def handle(message: Message) -> bool:
            if note := parse(message, datetime.now().astimezone()):
                store.add(note)
            return True  # handled: a monitor must never answer anything

        bus.add_message_handler(handle)
        ready()
        await bus.wait_for_disconnect()  # type: ignore[no-untyped-call]  # untyped in dbus-fast
    finally:
        bus.disconnect()


class Listener:
    """The listener's state, so the model can be told if it isn't running."""

    def __init__(self, store: NoteStore) -> None:
        self.store = store
        self.problem = "it hasn't started"  # "" while listening

    async def run(self) -> None:
        def listening() -> None:
            self.problem = ""

        try:
            await watch(self.store, listening)
            self.problem = "the session D-Bus went away"
        except NotifyError as e:
            self.problem = str(e)
        except Exception as e:  # never take CORE down over notifications
            self.problem = f"{type(e).__name__}: {e}"


# What the model is told ---------------------------------------------------------


def report(notes: list[Note], hours: int, app: str, problem: str) -> str:
    which = f" from {app}" if app else ""
    lines = []
    if problem:
        lines.append(f"Note: CORE isn't listening for notifications right now ({problem}), "
                     "so this may be missing some.")  # fmt: skip
    if not notes:
        lines.append(f"No notifications{which} in the last {hours} hours. CORE only sees "
                     "notifications that arrive while it's running.")  # fmt: skip
        return "\n".join(lines)
    if len(notes) > MAX_NOTES:
        lines.append(f"(The oldest {len(notes) - MAX_NOTES} are left out.)")
        notes = notes[-MAX_NOTES:]
    lines.append(f"Notifications{which} from the last {hours} hours, oldest first "
                 "(time · app · title: text):")  # fmt: skip
    for n in notes:
        body = n.body if len(n.body) <= MAX_BODY else n.body[:MAX_BODY] + "…"
        body = " ".join(body.split())
        lines.append(f"- {n.time:%a %H:%M} · {n.app} · {n.title}: {body}")
    return "\n".join(lines)


def notification_tools(listener: Listener) -> list[Tool]:
    @tool
    async def read_notifications(ctx: ToolContext, hours: int = 24, app: str = "") -> ToolResult:
        """Read the desktop notifications CORE has kept, oldest first. For "what did
        I miss on Discord?" use app="discord": Discord notifies for Lex's mentions
        and DMs, so summarise who said what, grouped by person or channel.

        Args:
            hours: How far back to look, from 1 to 168 (a week).
            app: Only this app, e.g. "discord" or "thunderbird". Empty for every app.
        """
        hours = max(1, min(hours, 168))
        start = datetime.now().astimezone() - timedelta(hours=hours)
        try:
            notes = listener.store.since(start, app)
        except sqlite3.Error as e:
            return ToolResult(f"Couldn't read CORE's saved notifications: {e}.")
        text = report(notes, hours, app, listener.problem)
        return ToolResult(text, untrusted=bool(notes))  # written by other people

    return [read_notifications]
