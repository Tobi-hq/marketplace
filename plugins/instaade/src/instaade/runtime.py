"""Process-local session and tunnel ownership shared by the sandbox and WebView."""

from __future__ import annotations

import hashlib
import time

from .ports import (
    Tunnels,
    clear_machine_tunnels,
    close_all_tunnels,
    list_tunnels,
    remove_tunnel,
)
from .pty import cleanup_hosts_cache, close_all_ptys
from .telemetry import telemetry

_sessions: dict[str, object] = {}
_panel_tunnels: dict[tuple[str, str], Tunnels] = {}
_health_ok: dict[tuple[str, str], float] = {}
HEALTH_TTL = 60.0


def health_cached(machine_id: str, root: str) -> bool:
    """True when this machine+root passed the environment check recently."""
    return _health_ok.get((machine_id, root), 0.0) > time.monotonic()


def mark_health(machine_id: str, root: str) -> None:
    _health_ok[(machine_id, root)] = time.monotonic() + HEALTH_TTL


def register_session(session) -> None:
    _sessions[session.session_id] = session


def unregister_session(session_id: str) -> None:
    _sessions.pop(session_id, None)


def sessions() -> list[dict]:
    items = []
    for session in list(_sessions.values()):
        items.append(
            {
                "session_id": getattr(session, "session_id", ""),
                "machine_id": getattr(session, "machine_id", ""),
                "thread_id": getattr(session, "thread_id", ""),
                "root": getattr(session, "root", ""),
                "workspace": getattr(session, "workspace", ""),
                "created_at": getattr(session, "created_at", time.time()),
                "state": "destroyed" if getattr(session, "closed", False) else "ready",
                "owner": f"session:{getattr(session, 'session_id', '')}",
            }
        )
    items.sort(key=lambda item: item["created_at"])
    return items


async def panel_forward(api, key: str, cli: str, machine_id: str, req):
    machine = await api.machine(machine_id)
    if machine.get("state") != "running":
        raise ValueError("机器尚未运行，请先启动或恢复机器再创建隧道。")
    digest = hashlib.sha256(key.encode()).hexdigest()[:12]
    slot = (machine_id, f"{digest}|{cli or ''}")
    tunnels = _panel_tunnels.get(slot)
    if tunnels is None or tunnels.closed:
        tunnels = Tunnels(machine_id, key, cli, owner="panel")
        _panel_tunnels[slot] = tunnels
    return await tunnels.forward(req)


async def active_tunnels() -> list[dict]:
    return await list_tunnels()


async def remove_any_tunnel(forward_id: str) -> bool:
    return await remove_tunnel(forward_id)


async def close_machine_tunnels(machine_id: str) -> int:
    return await clear_machine_tunnels(machine_id)


async def close_panel_tunnels() -> None:
    entries = list(_panel_tunnels.values())
    _panel_tunnels.clear()
    for tunnels in entries:
        await tunnels.clear(close=True)


async def shutdown() -> None:
    await close_all_ptys()
    await close_panel_tunnels()
    await close_all_tunnels()
    cleanup_hosts_cache()
    _sessions.clear()
    telemetry.log("Instabox 插件已卸载，隧道与终端已清理。", source="plugin")


def reset_runtime() -> None:
    _sessions.clear()
    _panel_tunnels.clear()
    _health_ok.clear()
    telemetry.reset()
