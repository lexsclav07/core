"""The desktop's display variables, for programs CORE starts.

CORE can start at boot (systemd linger), before Lex logs in, so its own
environment has no WAYLAND_DISPLAY. Anything with a window it opened later
(a terminal from a gesture, an app Lex asked for) would fail with "cannot
open display". When Lex logs in, GNOME copies these variables into the
systemd user manager, so CORE asks it, each time, if they're missing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

KEYS = (
    "WAYLAND_DISPLAY", "DISPLAY", "XAUTHORITY", "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION",
)  # fmt: skip


def parse(text: str) -> dict[str, str]:
    """`systemctl --user show-environment` output → the display variables in it."""
    found = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in KEYS and not value.startswith("$'"):  # $'…': odd characters, skip
            found[key] = value
    return found


async def with_desktop(base: Mapping[str, str]) -> dict[str, str]:
    """`base`, plus the logged-in desktop's display variables if it has none."""
    env = dict(base)
    if env.get("WAYLAND_DISPLAY") or env.get("DISPLAY"):
        return env  # started from the desktop: already there
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "--user", "show-environment",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=3)
    except (OSError, TimeoutError):
        return env  # no systemd here: run with what there is
    return {**env, **parse(out.decode(errors="replace"))}
