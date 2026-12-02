"""Credentials in GNOME Keyring, never in files (CLAUDE.md: Integrations).

The `keyring` package talks to GNOME Keyring through the Secret Service
D-Bus API. Each secret is stored under the service "core" with a short
name, e.g. "canvas-token". You can see them in Passwords and Keys (seahorse),
under Login → "core".

The keyring is locked until Lex logs in on the PC. CORE can start before
that (systemd linger) or be used over SSH, so a locked keyring is an
ordinary error with a message saying what to do, not a crash.
"""

from __future__ import annotations

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

SERVICE = "core"


class SecretsError(Exception):
    """GNOME Keyring couldn't be used. The message says what to do."""


def get(name: str) -> str | None:
    """A stored secret, or None if there isn't one."""
    try:
        return keyring.get_password(SERVICE, name)
    except KeyringError as e:
        raise SecretsError(_why(e)) from e


def put(name: str, value: str) -> None:
    try:
        keyring.set_password(SERVICE, name, value)
    except KeyringError as e:
        raise SecretsError(_why(e)) from e


def delete(name: str) -> None:
    """Forget a secret. Forgetting one that isn't there is fine."""
    try:
        keyring.delete_password(SERVICE, name)
    except PasswordDeleteError:
        pass
    except KeyringError as e:
        raise SecretsError(_why(e)) from e


def _why(error: KeyringError) -> str:
    if "locked" in str(error).lower() or type(error).__name__ == "KeyringLocked":
        return "GNOME Keyring is locked: log in on the PC once to unlock it"
    return f"GNOME Keyring isn't available ({error or type(error).__name__})"
