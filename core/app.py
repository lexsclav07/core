"""The Textual app: logo splash, then the chat screen (core/chat.py).

The look lives in core/theme.tcss. Colours follow GNOME: the accent colour
from Settings → Appearance becomes $primary, and light/dark follows the
desktop style unless config.toml says otherwise.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from pathlib import Path
from typing import Any, NamedTuple

from textual import events, work
from textual.app import App, ComposeResult, SystemCommand
from textual.screen import Screen
from textual.theme import Theme
from textual.widgets import Static

from core.agent.loop import Conversation
from core.agent.ollama_client import OllamaClient, OllamaError
from core.chat import ChatScreen
from core.config import Config, load_config, resolve_accent, resolve_dark, save_setting
from core.history import ChatStore
from core.logo import load_logo
from core.status import session_kind
from core.tools.canvas import Canvas, canvas_tools
from core.tools.notify import Listener, NoteStore, notification_tools
from core.tools.rice import undo_gnome_change
from core.tools.senses import look_at_screen, look_at_webcam
from core.tools.shell import run_command


class SplashScreen(Screen[None]):
    """Shows the logo while checking that Ollama is up. Any key skips it."""

    def compose(self) -> ComposeResult:
        yield Static(id="logo", markup=False)
        yield Static("connecting to Ollama…", id="splash-status")

    def on_mount(self) -> None:
        self.frames = load_logo()
        self.frame = 0
        self.query_one("#logo", Static).update(self.frames[0])
        if len(self.frames) > 1:
            self.set_interval(0.15, self._next_frame)
        self.set_timer(1.5, self._done)
        self._check_ollama()

    def _next_frame(self) -> None:
        self.frame = (self.frame + 1) % len(self.frames)
        self.query_one("#logo", Static).update(self.frames[self.frame])

    @work(exclusive=True)
    async def _check_ollama(self) -> None:
        status = self.query_one("#splash-status", Static)
        app = self.app
        assert isinstance(app, CoreApp)
        try:
            version = await app.client.version()
            status.update(f"Ollama {version} · {app.config.model.main}")
        except OllamaError:
            status.update("[b $error]Ollama not reachable[/] (is ollama.service running?)")

    def on_key(self, event: events.Key) -> None:
        event.stop()
        self._done()

    def _done(self) -> None:
        if self.is_current:
            self.dismiss()


class Palette(NamedTuple):
    background: str
    surface: str  # input box, dialogs
    panel: str  # selected rows, code
    foreground: str
    # Set explicitly: a Textual theme given only `primary` makes these from it
    # too, and a green accent would make the red "a sense is on" dot green.
    success: str
    warning: str
    error: str


# CORE's look: black (or white) with one accent colour, like Claude Code's
# terminal UI. Green/yellow/red are libadwaita's, so they match GNOME.
PALETTES = {
    True: Palette("#000000", "#0d0d0d", "#161616", "#e6e6e6", "#57e389", "#f6d32d", "#ff7b63"),
    False: Palette("#ffffff", "#f6f6f6", "#ebebeb", "#1d1d1d", "#1b8553", "#9c6e03", "#c01c28"),
}


# Markdown headings in replies: bold, like Claude Code's, not Textual's underlined H2.
HEADINGS = {f"markdown-h{n}-text-style": "bold" for n in range(1, 7)}


class CoreApp(App[None]):
    TITLE = "CORE"
    CSS_PATH = "theme.tcss"

    def __init__(self, config: Config | None = None) -> None:
        super().__init__()
        # No config: read it (lets `textual run --dev core.app:CoreApp` work).
        self.config = config = config or load_config()
        self.active_senses: set[str] = set()  # shown in red in the status bar
        self.store = ChatStore()  # saved chats, for /resume
        self.client = OllamaClient(config.ollama.url)
        self.canvas = Canvas(config.canvas.url)  # /due, the welcome box and the model share it
        self.notes = Listener(NoteStore(keep_days=config.notifications.keep_days))
        self.conversation = Conversation(
            self.client,
            config.model.main,
            num_ctx=config.model.num_ctx,
            think=config.model.think,
            tools=[
                run_command,
                undo_gnome_change,
                look_at_screen,
                look_at_webcam,
                *canvas_tools(self.canvas),
                *notification_tools(self.notes),
            ],  # fmt: skip
            cwd=str(Path.home()),
            session=session_kind(),
            vision_model=config.model.vision,
        )

    def on_mount(self) -> None:
        self.apply_theme()
        self.chat = ChatScreen()
        self.conversation.ui = self.chat
        self.push_screen(self.chat)
        self.push_screen(SplashScreen())
        if self.config.notifications.save:
            # Runs as long as CORE does; if it can't start, the model is told why.
            self.run_worker(self.notes.run(), group="notifications", exit_on_error=False)
        else:
            self.notes.problem = "[notifications] save = false in config.toml"

    def apply_theme(self) -> None:
        """Colours from [ui] accent and mode: black and light green unless changed."""
        dark = resolve_dark(self.config.ui.mode)
        accent = resolve_accent(self.config.ui.accent, dark)
        p = PALETTES[dark]
        # A new name for each look: setting the same theme name again wouldn't redraw.
        name = f"core-{'dark' if dark else 'light'}-{accent.lstrip('#')}"
        theme = Theme(
            name, primary=accent, secondary=accent, accent=accent, dark=dark,
            background=p.background, surface=p.surface, panel=p.panel,
            foreground=p.foreground, success=p.success, warning=p.warning, error=p.error,
            variables=HEADINGS,
        )  # fmt: skip
        self.register_theme(theme)
        self.theme = name

    def change_setting(self, section: str, key: str, value: str | bool) -> None:
        """Save one setting to config.toml and apply it now (/settings)."""
        save_setting(section, key, value)
        part = dataclasses.replace(getattr(self.config, section), **{key: value})
        self.config = dataclasses.replace(self.config, **{section: part})
        if (section, key) == ("model", "main"):
            self.conversation.model = str(value)
            self.chat.model_changed(str(value))
        elif (section, key) == ("model", "think"):
            self.conversation.think = bool(value)
        elif section == "ui":
            self.apply_theme()

    def get_system_commands(self, screen: Screen[Any]) -> Iterable[SystemCommand]:
        """CORE's own entries in the Ctrl+P command palette, above Textual's."""
        if isinstance(screen, ChatScreen):
            yield SystemCommand("New chat", "Forget this chat and start afresh (Ctrl+L)",
                                screen.action_new_chat)  # fmt: skip
            yield SystemCommand("Hand signs", "Gesture mode on or off (Ctrl+G)",
                                screen.action_gestures)  # fmt: skip
            yield SystemCommand("Talk", "Push-to-talk: record, then press again (Ctrl+T)",
                                screen.action_talk)  # fmt: skip
            yield SystemCommand("Help", "Keys, approvals, and where CORE keeps things (F1)",
                                screen.action_help)  # fmt: skip
            for name, tab, about in [
                ("Resume", "history", "Saved chats: search, carry one on, delete (/resume, F3)"),
                ("Activity", "activity", "Everything CORE ran or refused (/activity, F4)"),
                ("Settings", "settings", "Model, thinking, light/dark, accent (/settings, F5)"),
            ]:
                yield SystemCommand(name, about, lambda tab=tab: screen.action_show_tab(tab))
        yield from super().get_system_commands(screen)

    async def on_unmount(self) -> None:
        await self.client.aclose()


def main() -> None:
    CoreApp().run()
