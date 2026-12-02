"""Starting at boot: the display variables for apps CORE opens, and the
systemd/autostart files the installer fills in."""

import configparser
import os
import stat
from pathlib import Path

import pytest

from core.tools.desktop_env import parse, with_desktop

REPO = Path(__file__).parent.parent

SHOW_ENVIRONMENT = """\
HOME=/home/lex
WAYLAND_DISPLAY=wayland-0
XDG_SESSION_TYPE=wayland
XDG_CURRENT_DESKTOP=GNOME
DISPLAY=:0
SECRET_THING=$'odd\\nvalue'
PATH=/usr/bin
"""


def test_parse_keeps_only_display_variables() -> None:
    assert parse(SHOW_ENVIRONMENT) == {
        "WAYLAND_DISPLAY": "wayland-0", "XDG_SESSION_TYPE": "wayland",
        "XDG_CURRENT_DESKTOP": "GNOME", "DISPLAY": ":0",
    }  # fmt: skip


@pytest.fixture
def fake_systemctl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A `systemctl` on PATH that prints a logged-in desktop's environment."""
    log = tmp_path / "called"
    script = tmp_path / "systemctl"
    script.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\ncat <<'END'\n{SHOW_ENVIRONMENT}END\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return log


async def test_started_before_login_gets_the_display_from_systemd(fake_systemctl: Path) -> None:
    env = await with_desktop({"HOME": "/home/lex", "PATH": "/usr/bin"})
    assert env["WAYLAND_DISPLAY"] == "wayland-0" and env["HOME"] == "/home/lex"
    assert "SECRET_THING" not in env
    assert fake_systemctl.read_text().split() == ["--user", "show-environment"]


async def test_started_from_the_desktop_asks_nothing(fake_systemctl: Path) -> None:
    env = await with_desktop({"WAYLAND_DISPLAY": "wayland-1"})
    assert env == {"WAYLAND_DISPLAY": "wayland-1"} and not fake_systemctl.exists()


async def test_no_systemd_is_fine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))  # nothing to run here
    assert await with_desktop({"HOME": "/h"}) == {"HOME": "/h"}


def test_the_unit_runs_start_core_in_tmux() -> None:
    unit = configparser.ConfigParser(interpolation=None, strict=False)
    unit.optionxform = str  # type: ignore[assignment,method-assign]  # keys are case-sensitive
    unit.read(REPO / "systemd" / "core.service")
    assert unit["Service"]["ExecStart"] == "@REPO@/systemd/start-core"
    assert unit["Service"]["Type"] == "forking"
    assert unit["Install"]["WantedBy"] == "default.target"
    desktop = (REPO / "autostart" / "core.desktop").read_text()
    assert "Exec=@TERMINAL@ -- @REPO@/systemd/start-core --attach" in desktop
    for script in ("start-core", "install.sh"):
        assert os.access(REPO / "systemd" / script, os.X_OK), f"{script} must be executable"
