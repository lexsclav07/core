"""GNOME settings backups and "undo that" (CLAUDE.md rule 8): reading dconf
dumps, the change log, undo plans, then a real dconf on a private session
bus, and /undo in the chat screen."""

import os
import shutil
import subprocess
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from core.agent.ollama_client import OllamaClient
from core.agent.risk import Assessment
from core.app import CoreApp
from core.chat import ChatScreen
from core.config import Config
from core.tools import rice
from core.tools.pty_runner import CommandResult, RunningCommand
from core.tools.registry import ToolContext
from core.tools.rice import (
    Before,
    Change,
    Record,
    RiceLog,
    diff,
    parse_dump,
    quote,
    restore_plan,
    save_backup,
    undo_gnome_change,
)
from core.tools.shell import run_command
from core.welcome import Welcome
from core.widgets import ApprovalModal, CommandBlock

NOW = datetime(2026, 12, 31, 14, 30, 5)
IFACE = "/org/gnome/desktop/interface"
DUMP = """\
[org/gnome/desktop/interface]
color-scheme='prefer-dark'
gtk-theme='Adwaita'

[org/gnome/shell]
favorite-apps=['org.gnome.Nautilus.desktop', 'firefox.desktop']

[/]
top='a=b'
"""


@pytest.fixture(autouse=True)
def data_in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Backups, rice.db and the audit log go here, never in the real home."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path / "data" / "core"


class FakeView:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def attach(self, running: RunningCommand) -> None:
        pass

    def output(self, text: str) -> None:
        pass

    def finish(self, status: str, result: CommandResult | None = None) -> None:
        self.log.append(status)


class FakeUI:
    def __init__(self, approve: bool = True) -> None:
        self.answer = approve
        self.asked: list[tuple[str, str]] = []  # (command, explanation) Lex saw
        self.statuses: list[str] = []

    async def approve(self, command: str, a: Assessment, explanation: str, undo: str) -> bool:
        self.asked.append((command, explanation))
        return self.answer

    async def ask_password(self) -> str | None:
        return None

    async def command_view(self, command: str, assessment: Assessment) -> FakeView:
        return FakeView(self.statuses)

    def sense(self, name: str, active: bool) -> None:
        pass


def context(ui: FakeUI) -> ToolContext:
    return ToolContext(ui, str(Path.home()), "local")


def fake_dump(monkeypatch: pytest.MonkeyPatch, text: str | None) -> None:
    async def dump() -> str | None:
        return text

    monkeypatch.setattr(rice, "dump", dump)


# Reading dconf -------------------------------------------------------------------


def test_parse_dump_reads_sections_and_keys() -> None:
    values = parse_dump(DUMP)
    assert values[f"{IFACE}/color-scheme"] == "'prefer-dark'"
    assert values["/org/gnome/shell/favorite-apps"].startswith("['org.gnome.Nautilus")
    assert values["/top"] == "'a=b'"  # only the first = splits
    assert len(values) == 4


def test_diff_finds_added_changed_and_removed_keys() -> None:
    before = {"/a/x": "1", "/a/y": "2", "/a/gone": "3"}
    after = {"/a/x": "1", "/a/y": "5", "/a/new": "4"}
    assert diff(before, after) == [
        Change("/a/gone", "3", None),
        Change("/a/new", None, "4"),
        Change("/a/y", "2", "5"),
    ]


# Undo plans ----------------------------------------------------------------------


def record(id: int, *changes: Change) -> Record:
    return Record(id, NOW, f"command {id}", "backup.ini", list(changes))


def test_restore_plan_writes_old_values_and_resets_new_keys() -> None:
    last = record(1, Change(f"{IFACE}/color-scheme", "'default'", "'prefer-dark'"),
                  Change(f"{IFACE}/gtk-theme", None, "'Yaru'"))  # fmt: skip
    plan = restore_plan([last], {f"{IFACE}/color-scheme": "'prefer-dark'",
                                 f"{IFACE}/gtk-theme": "'Yaru'"})  # fmt: skip
    assert plan.command == (
        f"""dconf write {IFACE}/color-scheme "'default'" && dconf reset {IFACE}/gtk-theme"""
    )
    assert plan.lines == [
        "interface/color-scheme: 'prefer-dark' → 'default'",
        "interface/gtk-theme: 'Yaru' → back to the default",
    ]


def test_undoing_two_steps_goes_back_to_before_the_first() -> None:
    key = f"{IFACE}/color-scheme"
    newest = record(2, Change(key, "'prefer-dark'", "'prefer-light'"))
    older = record(1, Change(key, "'default'", "'prefer-dark'"))
    plan = restore_plan([newest, older], {key: "'prefer-light'"})
    assert plan.command == f"""dconf write {key} "'default'\""""


def test_keys_already_back_are_left_alone() -> None:
    key = f"{IFACE}/color-scheme"
    plan = restore_plan([record(1, Change(key, "'default'", "'prefer-dark'"))], {key: "'default'"})
    assert plan.command == "" and plan.lines == []


@pytest.mark.parametrize("value", [
    "'default'", "['a', 'b']", "uint32 300", "@as []", "\"it's\"", "'$HOME'",
    "'`id`'", "'wow!'", "'back\\\\slash'", "'two  spaces'",
])  # fmt: skip
def test_quote_survives_the_real_shell(value: str) -> None:
    out = subprocess.run(["bash", "-c", f"printf %s {quote(value)}"],
                         capture_output=True, text=True, check=True)  # fmt: skip
    assert out.stdout == value


def test_quote_is_readable_when_it_can_be() -> None:
    assert quote("'prefer-dark'") == "\"'prefer-dark'\""


# Backups and the change log ---------------------------------------------------------


def test_backups_in_the_same_second_get_their_own_file(data_in_tmp: Path) -> None:
    first, second = save_backup("one", NOW), save_backup("two", NOW)
    assert first.name == "dconf-20261231-143005.ini"
    assert second.name == "dconf-20261231-143005-1.ini"
    assert first.read_text() == "one" and second.read_text() == "two"


def test_old_backups_are_pruned_oldest_first(
    data_in_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rice, "KEEP_BACKUPS", 3)
    folder = data_in_tmp / "backups"
    folder.mkdir(parents=True)
    for n in range(4):
        old = folder / f"dconf-old-{n}.ini"
        old.write_text("x")
        os.utime(old, (1_000_000 + n, 1_000_000 + n))
    new = save_backup("new", NOW)
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        ["dconf-old-2.ini", "dconf-old-3.ini", new.name]
    )


def test_the_new_backup_is_kept_even_if_the_clock_went_back(
    data_in_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rice, "KEEP_BACKUPS", 2)
    folder = data_in_tmp / "backups"
    folder.mkdir(parents=True)
    for n in range(3):
        future = folder / f"dconf-future-{n}.ini"
        future.write_text("x")
        os.utime(future, (4_000_000_000 + n, 4_000_000_000 + n))
    new = save_backup("new", NOW)
    assert new.exists() and len(list(folder.iterdir())) == 2


def test_the_log_lists_changes_newest_first_until_undone(data_in_tmp: Path) -> None:
    log = RiceLog()
    one = log.add("cmd one", Path("b1.ini"), [Change("/a/x", None, "1")], NOW)
    two = log.add("cmd two", Path("b2.ini"), [Change("/a/y", "'p'", "'q'")], NOW)
    assert [r.command for r in log.recent(5)] == ["cmd two", "cmd one"]
    assert log.recent(1)[0].changes == [Change("/a/y", "'p'", "'q'")]
    log.mark_undone([two])
    assert [r.id for r in log.recent(5)] == [one]
    assert (data_in_tmp / "rice.db").exists()


async def test_only_commands_that_touch_gnome_are_backed_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def dump() -> str | None:
        raise AssertionError("dconf shouldn't be read for this command")

    monkeypatch.setattr(rice, "dump", dump)
    assert await rice.backup_before("sudo dnf install -y htop") is None
    fake_dump(monkeypatch, None)  # no dconf on this machine
    assert await rice.backup_before("gsettings set org.gnome.x y z") is None


async def test_nothing_recorded_when_nothing_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_dump(monkeypatch, DUMP)
    before = Before("gsettings set …", DUMP, Path("b.ini"))
    assert await rice.record_after(before) == []
    assert RiceLog().recent(5) == []


# The undo tool, without a real dconf -------------------------------------------------


async def test_nothing_to_undo() -> None:
    ui = FakeUI()
    result = await undo_gnome_change.call(context(ui), {})
    assert "nothing to undo" in result.text and ui.asked == []


async def test_settings_already_back_are_just_marked_undone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    RiceLog().add("c", Path("b.ini"), [Change(f"{IFACE}/color-scheme", "'prefer-dark'", "x")], NOW)
    fake_dump(monkeypatch, DUMP)  # color-scheme is 'prefer-dark' again
    ui = FakeUI()
    result = await undo_gnome_change.call(context(ui), {})
    assert "already back" in result.text and ui.asked == []
    assert RiceLog().recent(5) == []


async def test_too_many_keys_points_at_the_full_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    changes = [Change(f"/org/x/k{n}", None, "1") for n in range(rice.MAX_KEYS + 1)]
    RiceLog().add("dconf load / < theme.ini", Path("/b/dconf-1.ini"), changes, NOW)
    fake_dump(monkeypatch, "[org/x]\n" + "".join(f"k{n}=1\n" for n in range(50)))
    ui = FakeUI()
    result = await undo_gnome_change.call(context(ui), {})
    assert "dconf load / < /b/dconf-1.ini" in result.text and ui.asked == []
    assert len(RiceLog().recent(5)) == 1  # still there to undo another way


async def test_lex_saying_no_keeps_the_change_undoable(monkeypatch: pytest.MonkeyPatch) -> None:
    RiceLog().add("gsettings set … color-scheme prefer-dark", Path("b.ini"),
                  [Change(f"{IFACE}/color-scheme", "'default'", "'prefer-dark'")], NOW)  # fmt: skip
    fake_dump(monkeypatch, DUMP)
    ui = FakeUI(approve=False)
    result = await undo_gnome_change.call(context(ui), {})
    assert result.text.startswith("Not run")
    command, explanation = ui.asked[0]
    assert command == f"""dconf write {IFACE}/color-scheme "'default'\""""
    assert "gsettings set … color-scheme prefer-dark" in explanation
    assert "• interface/color-scheme: 'prefer-dark' → 'default'" in explanation
    assert len(RiceLog().recent(5)) == 1


# A real dconf, on a private session bus ---------------------------------------------


@pytest.fixture
def dconf_bus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A throwaway dconf: its own D-Bus and config folder, so Lex's settings are safe."""
    if shutil.which("dconf") is None or shutil.which("dbus-daemon") is None:
        pytest.skip("needs dconf and dbus-daemon")
    runtime = tmp_path / "run"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    # Started after the variables are set: dconf-service inherits them from it.
    daemon = subprocess.Popen(
        ["dbus-daemon", "--session", "--nofork", "--print-address"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )  # fmt: skip
    assert daemon.stdout is not None
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", daemon.stdout.readline().strip())
    try:
        if subprocess.run(["dconf", "write", "/probe", "1"], capture_output=True).returncode:
            pytest.skip("dconf-service isn't installed")
        subprocess.run(["dconf", "reset", "/probe"], check=True)
        yield
    finally:
        daemon.terminate()
        daemon.wait(5)


def dconf_read(key: str) -> str:
    return subprocess.run(["dconf", "read", key], capture_output=True, text=True).stdout.strip()


async def test_change_then_undo_then_redo_with_real_dconf(
    dconf_bus: None, data_in_tmp: Path
) -> None:
    subprocess.run(["dconf", "write", f"{IFACE}/gtk-theme", "'Adwaita'"], check=True)
    ui = FakeUI()
    change = (f"""dconf write {IFACE}/gtk-theme "'Yaru'" && """
              f"""dconf write {IFACE}/color-scheme "'prefer-dark'\"""")  # fmt: skip
    args = {"command": change, "explanation": "dark Yaru", "undo": "say undo that"}
    assert (await run_command.call(context(ui), args)).text.startswith("Exit code 0.")

    # Rule 8: a full backup from before the change, and the keys it changed.
    [backup] = (data_in_tmp / "backups").iterdir()
    assert "gtk-theme='Adwaita'" in backup.read_text()
    assert "color-scheme" not in backup.read_text()
    [last] = RiceLog().recent(5)
    assert last.command == change and last.backup == str(backup)
    assert last.changes == [Change(f"{IFACE}/color-scheme", None, "'prefer-dark'"),
                            Change(f"{IFACE}/gtk-theme", "'Adwaita'", "'Yaru'")]  # fmt: skip

    result = await undo_gnome_change.call(context(ui), {})
    assert result.text.startswith("Exit code 0."), result.text
    assert dconf_read(f"{IFACE}/gtk-theme") == "'Adwaita'"
    assert dconf_read(f"{IFACE}/color-scheme") == ""  # not set, as before
    assert ui.asked[-1][0] == (f"""dconf reset {IFACE}/color-scheme && """
                               f"""dconf write {IFACE}/gtk-theme "'Adwaita'\"""")  # fmt: skip

    # The undo was backed up and recorded too, so undoing it again redoes it.
    await undo_gnome_change.call(context(ui), {})
    assert dconf_read(f"{IFACE}/gtk-theme") == "'Yaru'"
    assert dconf_read(f"{IFACE}/color-scheme") == "'prefer-dark'"
    assert len(list((data_in_tmp / "backups").iterdir())) == 3


async def test_read_only_and_denied_commands_leave_no_backup(
    dconf_bus: None, data_in_tmp: Path
) -> None:
    read = {"command": f"dconf read {IFACE}/gtk-theme", "explanation": "", "undo": ""}
    await run_command.call(context(FakeUI()), read)  # safe tier: runs without asking
    write = {"command": f"dconf write {IFACE}/gtk-theme \"'Yaru'\"", "explanation": "",
             "undo": ""}  # fmt: skip
    await run_command.call(context(FakeUI(approve=False)), write)
    assert not (data_in_tmp / "backups").exists() and RiceLog().recent(5) == []


# /undo in the chat screen -----------------------------------------------------------


@pytest.fixture
def app(tmp_path: Path) -> CoreApp:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"version": "0.13.0", "models": []})

    core = CoreApp(Config())
    core.client = core.conversation.client = OllamaClient(
        "http://ollama", transport=httpx.MockTransport(handle)
    )
    return core


def capture_notes(chat: ChatScreen, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    notes: list[str] = []
    monkeypatch.setattr(chat, "notify", lambda message, **kw: notes.append(message))
    return notes


async def test_slash_undo_with_nothing_to_undo(
    app: CoreApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("escape")
        chat = app.screen
        assert isinstance(chat, ChatScreen)
        notes = capture_notes(chat, monkeypatch)
        await pilot.press(*"/undo", "enter")
        await pilot.pause(0.2)
        assert any("nothing to undo" in n for n in notes)
        assert len(app.conversation.history) == 1  # the model wasn't involved


async def test_slash_undo_shows_the_command_and_asks_first(
    app: CoreApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    RiceLog().add("gsettings set …", Path("b.ini"),
                  [Change(f"{IFACE}/color-scheme", "'default'", "'prefer-dark'")], NOW)  # fmt: skip
    fake_dump(monkeypatch, DUMP)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("escape")
        chat = app.screen
        assert isinstance(chat, ChatScreen)
        await pilot.press(*"/undo", "enter")
        for _ in range(40):
            await pilot.pause(0.05)
            if isinstance(app.screen, ApprovalModal):
                break
        assert isinstance(app.screen, ApprovalModal)
        await pilot.press("n")
        await pilot.pause(0.2)
        [block] = chat.query(CommandBlock)
        assert block.command.startswith(f"dconf write {IFACE}/color-scheme")
        assert not chat.query(Welcome)  # the command took its place
        assert len(RiceLog().recent(5)) == 1  # Lex said no: still undoable
        assert len(app.conversation.history) == 1
