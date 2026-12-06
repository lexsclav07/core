"""What's due on Canvas: /due in the chat, and "Due soon" in the welcome box.

    ⏺ Canvas · due in the next 7 days                    checked 4 min ago
      ⎿  Tue 1 Dec   2:00 pm  ENGG1001  Lab report 3     overdue
         Thu 3 Dec   7:00 pm  ENGG1001  Assignment 2     in 5 h
         Sat 5 Dec   9:00 am  MATH1110  Quiz 4           ✓ submitted

Red is overdue and not handed in, yellow is due within a day, dim is done.
The data comes from core/tools/canvas.py, which asks Canvas at most every
30 minutes.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from textual.content import Content
from textual.widgets import Static

from core.status import escape
from core.tools.canvas import Due, Snapshot, clock, day, relative, upcoming

TITLE_WIDTH = 44  # longer titles are cut, so the state column stays close


def colour(d: Due, now: datetime) -> str:
    if d.due < now:
        return "$error"  # only ones that aren't handed in get listed once past
    if d.submitted:
        return "dim"
    return "$warning" if d.due - now < timedelta(hours=24) else ""


def state(d: Due, now: datetime) -> str:
    if d.submitted:
        return "✓ submitted"
    return "overdue" if d.due < now else relative(d.due, now)


def cut(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def due_content(snap: Snapshot, now: datetime, days: int = 7) -> Content:
    overdue, soon = upcoming(snap, now, days)
    rows = overdue + soon
    parts: list[tuple[str, str] | str] = [
        ("⏺ ", "$primary"), ("Canvas", "bold"), f" · due in the next {days} days",
        (f"  checked {relative(snap.updated, now)}", "dim"),
    ]  # fmt: skip
    if not rows:
        parts += ["\n", ("  ⎿  ", "dim"), (f"Nothing due in the next {days} days.", "dim")]
    course_width = max((len(d.course) for d in rows), default=0)
    title_width = max((len(cut(d.title, TITLE_WIDTH)) for d in rows), default=0)
    for i, d in enumerate(rows):
        style = colour(d, now)
        parts += [
            "\n", ("  ⎿  " if i == 0 else "     ", "dim"),
            (f"{day(d.due):<10} {clock(d.due):>8}  ", "dim"),
            (f"{d.course:<{course_width}}  ", "bold"),
            (f"{cut(d.title, TITLE_WIDTH):<{title_width}}  ", style),
            (state(d, now), style or "dim"),
        ]  # fmt: skip
    notes = []
    if snap.source == "feed":
        notes.append("From the calendar feed, so CORE can't see what you've handed in.")
    week = [a for a in snap.announcements if a.posted >= now - timedelta(days=7)]
    if week:
        s = "s" * (len(week) != 1)
        notes.append(f"{len(week)} announcement{s} this week · ask CORE to read them")
    for note in notes:
        parts += ["\n", ("     " + note, "dim")]
    return Content.assemble(*parts)


def failed_content(message: str, hint: str = "") -> Content:
    parts: list[tuple[str, str] | str] = [
        ("⏺ ", "$error"), ("Canvas", "bold"), "\n", ("  ⎿  ", "dim"),
        (message[:1].upper() + message[1:], "$error"),
    ]  # fmt: skip
    if hint:
        parts += ["\n", ("     " + hint, "dim")]
    return Content.assemble(*parts)


class DueBlock(Static):
    """/due's answer in the chat. Says it's checking until the data comes."""

    def __init__(self, days: int = 7) -> None:
        super().__init__(classes="due")
        self.days = days

    def on_mount(self) -> None:
        self.update(Content.assemble(("⏺ ", "$warning"), ("Canvas", "bold"),
                                     ("  checking…", "dim")))  # fmt: skip

    def show(self, snap: Snapshot, now: datetime) -> None:
        self.update(due_content(snap, now, self.days))

    def failed(self, message: str, hint: str = "") -> None:
        self.update(failed_content(message, hint))


def due_soon_text(snap: Snapshot, now: datetime, limit: int = 3) -> str:
    """The welcome box's "Due soon": the next few things not handed in yet."""
    overdue, soon = upcoming(snap, now, 14)
    next_up = [d for d in overdue + soon if not d.submitted][:limit]
    lines = ["[b $primary]Due soon[/]"]
    for d in next_up:
        style = colour(d, now) or "$text-muted"
        lines.append(f"[@click=screen.due][$text-muted]›[/] {escape(d.course)} "
                     f"{escape(cut(d.title, 30))}[/] [{style}]{state(d, now)}[/]")  # fmt: skip
    if not next_up:
        lines.append("[$text-muted]Nothing in the next two weeks[/]")
    lines.append("[$text-muted]/due for more[/]")
    return "\n".join(lines)
