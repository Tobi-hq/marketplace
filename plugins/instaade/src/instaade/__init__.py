"""Native Instabox integration for Tobi."""

from hashlib import sha256

VERSION = "0.4.0"
DEFAULT_ROOT = "/data/workspace"
# UI and sandbox are loaded in the same plugin worker. Never persist credentials.
_choices: dict[bytes, str] = {}


def selected(key: str, settings: dict) -> str:
    return _choices.get(sha256(key.encode()).digest(), settings.get("machine_id") or "")


def choose(key: str, machine_id: str) -> None:
    _choices[sha256(key.encode()).digest()] = machine_id
