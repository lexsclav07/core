"""Canvas: the REST API and calendar feed (against a fake Canvas), the cache,
the keyring, and what the model and /due are told."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from textual.widgets import Static

from core import secrets
from core.agent.ollama_client import OllamaClient
from core.app import CoreApp
from core.chat import ChatScreen
from core.config import CanvasConfig, Config
from core.due import DueBlock
from core.tools import canvas as cv
from core.tools.canvas import (
    TZ,
    Canvas,
    CanvasCache,
    CanvasError,
    Due,
    Snapshot,
    canvas_tools,
    due_report,
    fetch_api,
    fetch_feed,
    plain_text,
    relative,
    short_course,
    when,
)
from core.tools.ics import parse_events
from core.tools.registry import ToolContext
from core.welcome import Welcome
from core.widgets import PasswordModal

BASE = "https://canvas.test"
NOW = datetime(2026, 12, 3, 14, 0, tzinfo=TZ)  # a Thursday afternoon in Sydney


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def item(title: str, course: int, due: datetime, kind: str = "assignment",
         submissions: Any = None) -> dict[str, Any]:  # fmt: skip
    return {
        "course_id": course, "plannable_type": kind, "plannable": {"title": title},
        "plannable_date": iso(due), "html_url": f"/courses/{course}/assignments/9",
        "submissions": {"submitted": False} if submissions is None else submissions,
    }  # fmt: skip


def fake_canvas(seen: list[httpx.Request], now: datetime = NOW) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.headers.get("authorization") != "Bearer tok":
            return httpx.Response(401, json={"errors": [{"message": "Invalid access token."}]})
        path = request.url.path
        if path == "/api/v1/courses":
            return httpx.Response(200, json=[
                {"id": 1, "course_code": "ENGG1001_2026_S2", "name": "Engineering Design"},
                {"id": 2, "course_code": "MATH1110", "name": "Maths 1"},
            ])  # fmt: skip
        if path == "/api/v1/planner/items" and "page" not in request.url.params:
            nxt = f'<{BASE}/api/v1/planner/items?page=2&per_page=100>; rel="next"'
            return httpx.Response(200, headers={"Link": nxt}, json=[
                item("Lab report 3", 1, now - timedelta(days=2)),  # overdue
                item("Quiz 4", 2, now + timedelta(days=2), "quiz", {"submitted": True}),
            ])  # fmt: skip
        if path == "/api/v1/planner/items":
            evil = '<https://evil.test/steal?page=3>; rel="next"'
            return httpx.Response(200, headers={"Link": evil}, json=[
                item("Assignment 2", 1, now + timedelta(hours=5)),
                item("Lecture", 1, now + timedelta(days=1), "calendar_event", False),
                item("Welcome!", 1, now, "announcement"),  # goes with announcements
            ])  # fmt: skip
        if path == "/api/v1/announcements":
            assert request.url.params.get_list("context_codes[]") == ["course_1", "course_2"]
            return httpx.Response(200, json=[{
                "title": "Lab moved", "context_code": "course_1",
                "posted_at": iso(now - timedelta(days=1)), "html_url": f"{BASE}/a/1",
                "message": "<p>The lab is in <b>ES204</b> now.</p><p>Bring&nbsp;goggles.</p>",
            }])  # fmt: skip
        return httpx.Response(404)

    return httpx.MockTransport(handle)


FEED = (
    "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART:20261205T125900Z\r\n"
    "SUMMARY:Assignment 2 [ENGG1001 Engineering Des\r\n ign]\r\n"
    "URL;VALUE=URI:https://canvas.test/courses/1/assignments/2\r\nEND:VEVENT\r\n"
    "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20261208\r\nSUMMARY:Field trip\\, bring lunch\r\n"
    "END:VEVENT\r\nBEGIN:VEVENT\r\nDTSTART:20250101T000000Z\r\nSUMMARY:Old\r\nEND:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


# Small pieces -------------------------------------------------------------------


def test_ics_unfolds_unescapes_and_reads_every_kind_of_time() -> None:
    text = FEED + (
        "BEGIN:VEVENT\nDTSTART;TZID=Australia/Perth:20261210T090000\nSUMMARY:Perth\nEND:VEVENT\n"
        "BEGIN:VEVENT\nDTSTART:20261211T090000\nSUMMARY:Floating\nEND:VEVENT\n"
    )
    events = {e.summary: e for e in parse_events(text, TZ)}
    assert events["Assignment 2 [ENGG1001 Engineering Design]"].start == datetime(
        2026, 12, 5, 12, 59, tzinfo=UTC)  # fmt: skip
    trip = events["Field trip, bring lunch"]
    assert trip.all_day and trip.start == datetime(2026, 12, 8, tzinfo=TZ)
    assert events["Perth"].start.utcoffset() == timedelta(hours=8)
    assert events["Floating"].start.tzinfo is TZ  # no zone given: Sydney


@pytest.mark.parametrize(("name", "code"), [
    ("ENGG1001_2026_S2", "ENGG1001"), ("MATH1110 Maths 1", "MATH1110"),
    ("Engineering Design", "Engineering Design"),
])  # fmt: skip
def test_short_course(name: str, code: str) -> None:
    assert short_course(name) == code


def test_plain_text_from_announcement_html() -> None:
    html = "<p>The lab is in <b>ES204</b> now.</p><p>Bring&nbsp;goggles.</p><ul><li>a</li></ul>"
    assert plain_text(html) == "The lab is in ES204 now.\nBring goggles.\na"


@pytest.mark.parametrize(("delta", "text"), [
    (timedelta(minutes=20), "in 20 min"), (timedelta(hours=5), "in 5 h"),
    (timedelta(days=1), "tomorrow"), (timedelta(days=4), "in 4 days"),
    (-timedelta(hours=3), "3 h ago"), (-timedelta(days=2), "2 days ago"),
    (-timedelta(days=1, hours=1), "1 day ago"), (-timedelta(minutes=5), "5 min ago"),
    (timedelta(seconds=10), "just now"),
])  # fmt: skip
def test_relative_times(delta: timedelta, text: str) -> None:
    assert relative(NOW + delta, NOW) == text


def test_when_is_sydney_time() -> None:
    assert when(datetime(2026, 12, 5, 12, 59, tzinfo=UTC)) == "Sat 5 Dec 11:59 pm"
    assert when(datetime(2026, 12, 4, 22, 0, tzinfo=UTC)) == "Sat 5 Dec 9:00 am"


# Fetching ----------------------------------------------------------------------


async def test_fetch_api_reads_due_dates_and_announcements() -> None:
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=fake_canvas(seen)) as client:
        snap = await fetch_api(client, BASE, "tok", NOW)
    assert [(d.course, d.title, d.kind, d.submitted) for d in snap.due] == [
        ("ENGG1001", "Lab report 3", "assignment", False),
        ("ENGG1001", "Assignment 2", "assignment", False),
        ("ENGG1001", "Lecture", "event", None),
        ("MATH1110", "Quiz 4", "quiz", True),
    ]  # sorted by due date; the announcement item isn't a due date
    assert snap.due[0].url == f"{BASE}/courses/1/assignments/9"
    (post,) = snap.announcements
    assert (post.course, post.title, post.text) == (
        "ENGG1001", "Lab moved", "The lab is in ES204 now.\nBring goggles.")  # fmt: skip
    assert all(r.url.host == "canvas.test" for r in seen)  # the Link to evil.test wasn't followed


async def test_a_bad_token_says_so() -> None:
    async with httpx.AsyncClient(transport=fake_canvas([])) as client:
        with pytest.raises(CanvasError, match="didn't accept the access token") as error:
            await fetch_api(client, BASE, "expired", NOW)
    assert error.value.bad_credential


async def test_canvas_down_points_at_the_url() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nope")

    async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as client:
        with pytest.raises(CanvasError, match=r"\[canvas\] url"):
            await fetch_api(client, BASE, "tok", NOW)


async def test_fetch_feed_reads_the_calendar() -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=FEED))
    async with httpx.AsyncClient(transport=transport) as client:
        snap = await fetch_feed(client, "webcal://canvas.test/feeds/calendars/user_x.ics", NOW)
    assert [(d.course, d.title, d.kind, d.submitted) for d in snap.due] == [
        ("ENGG1001", "Assignment 2", "assignment", None),
        ("", "Field trip, bring lunch", "event", None),
    ]  # "Old" is outside the window
    assert snap.source == "feed" and not snap.announcements


# The service: keyring, cache, refresh ------------------------------------------


@pytest.fixture
def keyring(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    stored: dict[str, str] = {}
    monkeypatch.setattr(secrets, "get", stored.get)
    monkeypatch.setattr(secrets, "put", stored.__setitem__)
    monkeypatch.setattr(secrets, "delete", lambda name: stored.pop(name, None))
    return stored


@pytest.fixture
def service(tmp_path: Path, keyring: dict[str, str]) -> tuple[Canvas, list[httpx.Request]]:
    seen: list[httpx.Request] = []
    return Canvas(BASE, CanvasCache(tmp_path / "canvas.db"), fake_canvas(seen)), seen


async def test_connect_keeps_a_token_or_a_feed_url_in_the_keyring(
    service: tuple[Canvas, list[httpx.Request]], keyring: dict[str, str]
) -> None:
    canvas, _ = service
    assert await canvas.credential() is None
    assert await canvas.connect(" tok \n") == "token"
    assert keyring == {cv.TOKEN: "tok"} and await canvas.credential() == ("token", "tok")
    assert await canvas.connect("https://canvas.test/feeds/calendars/user_x.ics") == "feed"
    assert list(keyring) == [cv.FEED]  # one or the other, never both
    await canvas.disconnect()
    assert keyring == {}


async def test_canvas_is_asked_at_most_every_half_hour(
    service: tuple[Canvas, list[httpx.Request]], monkeypatch: pytest.MonkeyPatch
) -> None:
    canvas, seen = service
    with pytest.raises(CanvasError, match="isn't connected"):
        await canvas.refresh()
    await canvas.connect("tok")
    first = await canvas.refresh()
    asked = len(seen)
    assert asked > 0 and (await canvas.refresh()).updated == first.updated
    assert len(seen) == asked  # the cached copy
    await canvas.refresh(force=True)
    assert len(seen) == 2 * asked
    stale = Snapshot(datetime.now(TZ) - timedelta(minutes=31), "token")
    canvas.cache.save(stale)
    await canvas.refresh()
    assert len(seen) == 3 * asked


def test_cache_round_trip(tmp_path: Path) -> None:
    cache = CanvasCache(tmp_path / "c.db")
    assert cache.load() is None
    snap = Snapshot(NOW, "token", [Due("Quiz", "MATH1110", NOW, "u", "quiz", True)],
                    [cv.Announcement("Hi", "ENGG1001", NOW, "text", "u")])  # fmt: skip
    cache.save(snap)
    assert cache.load() == snap


# What the model and /due are told -----------------------------------------------


def snapshot() -> Snapshot:
    return Snapshot(NOW - timedelta(minutes=5), "token", [
        Due("Lab report 3", "ENGG1001", NOW - timedelta(days=2), "u1", submitted=False),
        Due("Old quiz", "MATH1110", NOW - timedelta(days=3), "u2", "quiz", True),
        Due("Assignment 2", "ENGG1001", NOW + timedelta(hours=5), "u3", submitted=False),
        Due("Quiz 4", "MATH1110", NOW + timedelta(days=2), "u4", "quiz", True),
        Due("Exam", "MATH1110", NOW + timedelta(days=20), "u5", "event"),
    ])  # fmt: skip


def test_due_report_lists_overdue_then_upcoming() -> None:
    report = due_report(snapshot(), NOW, 7)
    assert "now is Thu 3 Dec 2:00 pm" in report and "checked 5 min ago" in report
    overdue, upcoming = report.split("Due in the next 7 days:")
    assert "Lab report 3" in overdue and "was due Tue 1 Dec 2:00 pm (2 days ago)" in overdue
    assert "Old quiz" not in report  # submitted and past: done
    assert "Assignment 2" in upcoming and "(in 5 h) · not submitted" in upcoming
    assert "Quiz 4" in upcoming and "submitted" in upcoming
    assert "Exam" not in report and "Exam" in due_report(snapshot(), NOW, 30)


async def test_tools_mark_canvas_text_untrusted(
    service: tuple[Canvas, list[httpx.Request]],
) -> None:
    canvas, _ = service
    due, announcements = canvas_tools(canvas)
    ctx = ToolContext(ui=None, cwd=".", session="local")  # type: ignore[arg-type]
    result = await due.call(ctx, {})
    assert "type /due" in result.text and not result.untrusted  # not connected yet
    await canvas.connect("tok")
    result = await due.call(ctx, {"days": "14"})
    assert "Canvas (checked" in result.text and result.untrusted
    result = await announcements.call(ctx, {"days": 30})
    assert result.untrusted
    assert due.schema()["function"]["parameters"]["required"] == []


# /due in the real chat screen ------------------------------------------------------


def quiet_ollama() -> OllamaClient:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"version": "0.13.0", "models": []})

    return OllamaClient("http://ollama", transport=httpx.MockTransport(handle))


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keyring: dict[str, str]) -> CoreApp:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    core = CoreApp(Config(canvas=CanvasConfig(BASE)))
    core.client = core.conversation.client = quiet_ollama()
    core.canvas.transport = fake_canvas([], datetime.now(TZ))
    return core


async def due_text(pilot: Any) -> str:
    for _ in range(60):
        await pilot.pause(0.05)
        blocks = pilot.app.screen.query(DueBlock)
        if blocks and "checking" not in (text := str(blocks.last().render())):
            return text
    raise AssertionError("/due never finished")


async def test_due_connects_canvas_then_lists_what_is_due(
    app: CoreApp, keyring: dict[str, str]
) -> None:
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("escape")
        await pilot.press(*"/due", "enter")
        await pilot.pause(0.2)
        assert isinstance(app.screen, PasswordModal)
        await pilot.press(*"tok", "enter")
        text = await due_text(pilot)
        assert keyring == {cv.TOKEN: "tok"}
        # Never in the chat: the conversation still holds only the system prompt.
        assert [m["role"] for m in app.conversation.history] == ["system"]
        lines = text.splitlines()
        assert lines[0].startswith("⏺ Canvas · due in the next 7 days")
        assert "Lab report 3" in lines[1] and lines[1].endswith("overdue")
        assert any("Quiz 4" in line and "✓ submitted" in line for line in lines)
        assert "1 announcement this week" in text
        chat = app.screen
        assert isinstance(chat, ChatScreen) and not chat.query(Welcome)
        # Next time it's in the welcome box, straight from the cache.
        await pilot.press("ctrl+l")
        await pilot.pause(0.2)
        due = str(chat.query_one("#welcome-due", Static).render())
        assert due.startswith("Due soon") and "Lab report 3" in due


async def test_a_rejected_token_is_forgotten(app: CoreApp, keyring: dict[str, str]) -> None:
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("escape")
        await pilot.press(*"/due", "enter")
        await pilot.pause(0.2)
        await pilot.press(*"expired", "enter")
        text = await due_text(pilot)
        assert "Canvas didn't accept the access token" in text
        assert "type /due to connect again" in text and keyring == {}


async def test_esc_at_the_token_box_connects_nothing(app: CoreApp, keyring: dict[str, str]) -> None:
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("escape")
        await pilot.press(*"/due", "enter")
        await pilot.pause(0.2)
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert isinstance(app.screen, ChatScreen) and keyring == {}
        assert not app.screen.query(DueBlock)
