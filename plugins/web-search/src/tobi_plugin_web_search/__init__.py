"""Tobi Web Search & Fetch Stable Tier Plugin."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .plugin import app as app


def __getattr__(name: str) -> Any:
    if name == "app":
        from .plugin import app as _app

        return _app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["app"]
