"""Concurrent npm version checker for installed DeepSeek Harness (dsh) bundles."""

from __future__ import annotations

import asyncio
import json
import re
import urllib.parse
import urllib.request
from typing import Any

_LOCAL_PATH_RE = re.compile(r"^(?:[a-zA-Z]:[\\/]|/|\.{1,2}[\\/]|file:)")
_SEMVER_CORE_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-(.+))?$")


def extract_npm_package_name(record: dict[str, Any]) -> str | None:
    """Return the bare npm package name for an installed bundle, or None if local."""
    raw_spec = str(record.get("package_spec") or "").strip()
    if raw_spec and (_LOCAL_PATH_RE.match(raw_spec) or raw_spec.lower().endswith((".tgz", ".tar.gz"))):
        return None
    candidate = raw_spec or str(record.get("name") or "").strip()
    if not candidate:
        return None
    # Strip trailing @version / @tag while preserving leading @scope/name
    if candidate.startswith("@"):
        slash = candidate.find("/")
        if slash == -1:
            return None
        at_ver = candidate.find("@", slash + 1)
        return candidate[:at_ver] if at_ver != -1 else candidate
    at_ver = candidate.find("@")
    return candidate[:at_ver] if at_ver != -1 else candidate


def is_newer_version(current: str, latest: str) -> bool:
    """Return True if ``latest`` is strictly newer than ``current``."""
    cur = (current or "").strip()
    lat = (latest or "").strip()
    if not lat or cur == lat:
        return False
    m_cur = _SEMVER_CORE_RE.match(cur)
    m_lat = _SEMVER_CORE_RE.match(lat)
    if not m_cur or not m_lat:
        return cur != lat
    cur_tuple = (int(m_cur.group(1)), int(m_cur.group(2)), int(m_cur.group(3)))
    lat_tuple = (int(m_lat.group(1)), int(m_lat.group(2)), int(m_lat.group(3)))
    if lat_tuple != cur_tuple:
        return lat_tuple > cur_tuple
    # Same X.Y.Z: stable (no prerelease) is newer than prerelease
    cur_pre = m_cur.group(4) or ""
    lat_pre = m_lat.group(4) or ""
    if cur_pre and not lat_pre:
        return True
    if not cur_pre and lat_pre:
        return False
    return lat_pre > cur_pre


def _fetch_latest_sync(pkg_name: str, registry_url: str, timeout: float = 8.0) -> str | None:
    reg = (registry_url or "https://registry.npmmirror.com").rstrip("/")
    if not reg.startswith("https://"):
        reg = "https://registry.npmmirror.com"
    encoded = urllib.parse.quote(pkg_name, safe="@/")
    url = f"{reg}/{encoded}/latest"
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "tobi-dsh-compat/0.6"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        ver = str(data.get("version") or "").strip()
        return ver or None
    except Exception:
        return None


async def check_all_bundle_updates(
    records: list[dict[str, Any]],
    *,
    registry_override: str = "",
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    """Concurrently check npm latest versions for all npm-installed bundles."""
    sem = asyncio.Semaphore(6)

    async def _check_one(rec: dict[str, Any]) -> dict[str, Any]:
        src = str(rec.get("source_path") or "")
        cur_ver = str(rec.get("version") or "0.0.0")
        pkg_name = extract_npm_package_name(rec)
        reg = (registry_override or str(rec.get("registry_url") or "") or "https://registry.npmmirror.com").strip()
        if not pkg_name:
            return {
                "source_path": src,
                "name": str(rec.get("name") or ""),
                "package_name": None,
                "current_version": cur_ver,
                "latest_version": None,
                "has_update": False,
                "updatable": False,
            }
        async with sem:
            latest = await asyncio.to_thread(_fetch_latest_sync, pkg_name, reg, timeout)
        return {
            "source_path": src,
            "name": str(rec.get("name") or pkg_name),
            "package_name": pkg_name,
            "registry_url": reg,
            "current_version": cur_ver,
            "latest_version": latest,
            "has_update": bool(latest and is_newer_version(cur_ver, latest)),
            "updatable": True,
        }

    return list(await asyncio.gather(*(_check_one(r) for r in records)))
