"""The user's Google sign-in for the built-in connector. It is in the macOS Keychain and nowhere else.

scripts/setup_google_mcp.py saves it, once, after the user signed in on Google's own page. Only scripts/google_mcp_server.py reads it.
"""
from __future__ import annotations

import json

from .vault import Keychain, VaultError

SERVICE, ACCOUNT = "Cortex Engine Google", "google-workspace"
# As little as the tools need. gmail.compose is for drafts and for sending them.
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/drive.readonly",
]
NOT_CONNECTED = "Google is not connected yet. In Terminal, in the Cortex Engine folder, run: {python} scripts/setup_google_mcp.py"
_NEEDED = ("client_id", "client_secret", "refresh_token")


def open_keychain() -> Keychain:
    return Keychain(SERVICE)


def save(found: dict[str, str], keychain=None) -> None:
    (keychain or open_keychain()).set(ACCOUNT, json.dumps({key: found[key] for key in _NEEDED}).encode())


def load(keychain=None) -> dict[str, str] | None:
    raw = (keychain or open_keychain()).get(ACCOUNT)
    try:
        found = json.loads(raw) if raw else None
        return found if found and all(isinstance(found.get(key), str) and found[key] for key in _NEEDED) else None
    except (ValueError, AttributeError):
        return None


def forget(keychain=None) -> None:
    (keychain or open_keychain()).delete(ACCOUNT)


def is_connected() -> bool:
    try:
        return load() is not None
    except VaultError:
        return False
