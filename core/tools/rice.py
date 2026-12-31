"""GNOME settings backups, and "undo that" (CLAUDE.md safety rule 8).

GNOME keeps its settings (dark mode, wallpaper, fonts, extensions, keyboard
shortcuts…) in one database, dconf. Before an approved command that might
change them runs (one that uses gsettings, dconf or gnome-extensions), CORE
saves all of dconf:

    ~/.local/share/core/backups/dconf-20261221-143005.ini

After the command, CORE reads dconf again and keeps just the keys that
changed, with their old and new values, in ~/.local/share/core/rice.db.
"Undo that" (or /undo) puts the old values back, only for those keys, so
anything else that changed since is left alone. The undo is itself backed
up and recorded, so undoing it again redoes the change.

For a bigger rollback by hand, a full backup can be loaded back:
    dconf load / < ~/.local/share/core/backups/dconf-….ini
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from core.tools.registry import ToolContext, ToolResult, tool

TOUCHES_GNOME = re.compile(r"\b(gsettings|dconf|gnome-extensions)\b")
KEEP_BACKUPS = 50  # full dumps kept; the oldest go first
MAX_KEYS = 40  # more than this in one undo: too long to read in the y/n box


@dataclass(frozen=True)
class Change:
    path: str  # e.g. /org/gnome/desktop/interface/color-scheme
    before: str | None  # GVariant text, e.g. 'default'; None: the key wasn't set
    after: str | None


@dataclass(frozen=True)
class Record:
    id: int
    time: datetime
    command: str
    backup: str
    changes: list[Change]


@dataclass(frozen=True)
class Before:
    """dconf as it was just before a command ran."""

    command: str
    dump: str
    backup: Path


# Reading dconf ---------------------------------------------------------------


async def dump() -> str | None:
    """Everything in dconf as text, or None if dconf can't be read."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "dconf", "dump", "/",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
    except (OSError, TimeoutError):
        return None
    return out.decode(errors="replace") if proc.returncode == 0 else None


def parse_dump(text: str) -> dict[str, str]:
    """`dconf dump /` output → {"/org/gnome/…/key": "value as GVariant text"}.

    It's a keyfile: [org/gnome/desktop/interface] sections with key=value lines.
    """
    values: dict[str, str] = {}
    section = ""
    for line in text.splitlines():
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip("/")
            continue
        key, sep, value = line.partition("=")
        if sep and key and not line.startswith("#"):
            values[f"/{section}/{key}" if section else f"/{key}"] = value
    return values


def diff(before: dict[str, str], after: dict[str, str]) -> list[Change]:
    keys = sorted(set(before) | set(after))
    return [Change(k, before.get(k), after.get(k)) for k in keys if before.get(k) != after.get(k)]


# Backups and the change log ----------------------------------------------------


def data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "core"


def save_backup(text: str, now: datetime) -> Path:
    folder = data_dir() / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"dconf-{now:%Y%m%d-%H%M%S}.ini"
    n = 1
    while path.exists():  # two in the same second
        path = folder / f"dconf-{now:%Y%m%d-%H%M%S}-{n}.ini"
        n += 1
    path.write_text(text)
    # Oldest first. The new one is never pruned, even if the clock went back.
    others = [p for p in folder.glob("dconf-*.ini") if p != path]
    others.sort(key=lambda p: p.stat().st_mtime_ns)
    for old in others[: max(0, len(others) - (KEEP_BACKUPS - 1))]:
        old.unlink(missing_ok=True)
    return path


class RiceLog:
    """What CORE changed in GNOME, newest last, in rice.db."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or data_dir() / "rice.db"

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS changes (id INTEGER PRIMARY KEY, "
                       "time TEXT NOT NULL, command TEXT NOT NULL, backup TEXT NOT NULL, "
                       "changes TEXT NOT NULL, undone INTEGER NOT NULL DEFAULT 0)")  # fmt: skip
            yield db

    def add(self, command: str, backup: Path, changes: list[Change], now: datetime) -> int:
        data = json.dumps([[c.path, c.before, c.after] for c in changes])
        with self._db() as db:
            cursor = db.execute(
                "INSERT INTO changes (time, command, backup, changes) VALUES (?, ?, ?, ?)",
                (now.isoformat(), command, str(backup), data),
            )
            return int(cursor.lastrowid or 0)

    def recent(self, count: int) -> list[Record]:
        """The newest `count` changes not undone yet, newest first."""
        with self._db() as db:
            rows = db.execute(
                "SELECT id, time, command, backup, changes FROM changes "
                "WHERE undone = 0 ORDER BY id DESC LIMIT ?",
                (count,),
            ).fetchall()
        return [
            Record(i, datetime.fromisoformat(t), cmd, backup,
                   [Change(*c) for c in json.loads(changes)])
            for i, t, cmd, backup, changes in rows
        ]  # fmt: skip

    def mark_undone(self, ids: list[int]) -> None:
        with self._db() as db:
            db.executemany("UPDATE changes SET undone = 1 WHERE id = ?", [(i,) for i in ids])


# Around a command (called by shell.py) --------------------------------------------


async def backup_before(command: str) -> Before | None:
    """Rule 8: save all of dconf before a command that might change GNOME runs."""
    if not TOUCHES_GNOME.search(command):
        return None
    text = await dump()
    if text is None:
        return None  # no dconf here (e.g. a server): nothing to back up
    return Before(command, text, save_backup(text, datetime.now()))


async def record_after(before: Before, log: RiceLog | None = None) -> list[Change]:
    """Keep what the command changed, for "undo that"."""
    text = await dump()
    if text is None:
        return []
    changes = diff(parse_dump(before.dump), parse_dump(text))
    if changes:
        (log or RiceLog()).add(before.command, before.backup, changes, datetime.now())
    return changes


# Undo ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    command: str  # dconf write/reset for each key, joined with &&
    lines: list[str]  # what changes, for Lex to read


def restore_plan(records: list[Record], current: dict[str, str]) -> Plan:
    """Put back the values from before `records` (newest first)."""
    target: dict[str, str | None] = {}
    for record in records:  # newest first, so the oldest record's "before" wins
        for change in record.changes:
            target[change.path] = change.before
    steps, lines = [], []
    for path, value in sorted(target.items()):
        now = current.get(path)
        if now == value:
            continue  # already back to how it was
        name = "/".join(path.rsplit("/", 2)[-2:])  # interface/color-scheme
        if value is None:
            steps.append(f"dconf reset {path}")
            lines.append(f"{name}: {now} → back to the default")
        else:
            steps.append(f"dconf write {path} {quote(value)}")
            lines.append(f"{name}: {now if now is not None else 'default'} → {value}")
    return Plan(" && ".join(steps), lines)


def quote(value: str) -> str:
    """Shell-quote a GVariant value, readably: "'prefer-dark'" over '"'"' soup."""
    if re.fullmatch(r'[^"$`\\!]*', value):
        return f'"{value}"'
    return shlex.quote(value)


@tool
async def undo_gnome_change(ctx: ToolContext, steps: int = 1) -> ToolResult:
    """Undo CORE's most recent change to GNOME settings (dark mode, theme,
    wallpaper, fonts, extensions, shortcuts…) by putting the old values back.
    Use it when Lex says "undo that" or "put it back" after a settings change.
    Lex sees exactly what changes back and approves it first.

    Args:
        steps: How many of CORE's recent settings changes to undo, newest
            first. 1 is just the last one.
    """
    from core.tools.shell import run_command  # here, as shell.py imports this module

    log = RiceLog()
    records = log.recent(max(1, min(steps, 10)))
    if not records:
        return ToolResult("There's nothing to undo: CORE has no record of changing GNOME "
                          "settings (or it has undone them all already).")  # fmt: skip
    text = await dump()
    if text is None:
        return ToolResult("Can't undo: dconf (GNOME's settings database) couldn't be read.")
    plan = restore_plan(records, parse_dump(text))
    if not plan.command:
        log.mark_undone([r.id for r in records])
        return ToolResult("Nothing to do: those settings are already back to how they were.")
    if len(plan.lines) > MAX_KEYS:
        oldest = records[-1].backup
        return ToolResult(
            f"That's {len(plan.lines)} settings, too many to undo one by one. The full "
            f"backup from before is {oldest}. Loading it (`dconf load / < {oldest}`) "
            "would also undo everything else changed since, so that's Lex's call."
        )
    what = "; ".join(r.command for r in records)
    result = await run_command.call(ctx, {
        "command": plan.command,
        "explanation": f"Puts back the GNOME settings CORE changed with: {what}\n"
                       + "\n".join(f"• {line}" for line in plan.lines),
        "undo": "Say \"undo that\" again: CORE backs these settings up first too.",
    })  # fmt: skip
    if result.text.startswith("Exit code 0."):
        log.mark_undone([r.id for r in records])
    return result
