"""Persistent registry and safe metadata extraction for installed dsh bundles."""

from __future__ import annotations

import base64
import json
import shutil
from pathlib import Path
from typing import Any

from .manifest import DshBundleSpec

_MAX_ICON_BYTES = 65_536
_MAX_README_BYTES = 32_768


def default_registry_path(bundles_dir: Path) -> Path:
    return bundles_dir / "registry.json"


def _read_icon_data_url(pkg_dir: Path, pkg_data: dict[str, Any]) -> str:
    candidates: list[Path] = []
    raw_icon = pkg_data.get("icon")
    if isinstance(raw_icon, str) and raw_icon.strip():
        candidates.append((pkg_dir / raw_icon).resolve())
    for fallback in ("icon.svg", "assets/icon.svg", "icon.png", "assets/icon.png"):
        candidates.append((pkg_dir / fallback).resolve())

    pkg_root = pkg_dir.resolve()
    for p in candidates:
        try:
            p.relative_to(pkg_root)
        except ValueError:
            continue
        if not p.is_file() or p.stat().st_size > _MAX_ICON_BYTES:
            continue
        suffix = p.suffix.lower()
        mime = {
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
        }.get(suffix)
        if not mime:
            continue
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{b64}"
    return ""


def _read_readme_markdown(pkg_dir: Path) -> str:
    for name in ("README.zh-CN.md", "README.zh.md", "README.md", "readme.md"):
        p = pkg_dir / name
        if p.is_file():
            raw = p.read_bytes()[:_MAX_README_BYTES]
            return raw.decode("utf-8", errors="ignore")
    return ""


def extract_bundle_metadata(spec: DshBundleSpec) -> dict[str, Any]:
    """Extract display metadata (description, icon data URL, README) without running JS."""
    src = Path(spec.source_path)
    pkg_dir = src if src.is_dir() else src.parent
    pkg_data: dict[str, Any] = {}
    pkg_json = pkg_dir / "package.json"
    if pkg_json.is_file():
        try:
            loaded = json.loads(pkg_json.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                pkg_data = loaded
        except json.JSONDecodeError:
            pass

    return {
        "name": spec.name,
        "version": spec.version,
        "description": str(pkg_data.get("description") or "").strip(),
        "icon_data_url": _read_icon_data_url(pkg_dir, pkg_data),
        "readme_markdown": _read_readme_markdown(pkg_dir),
    }


class DshBundleRegistry:
    """JSON-backed persistent store for installed/trusted dsh bundles."""

    def __init__(self, bundles_dir: Path) -> None:
        self._bundles_dir = bundles_dir.expanduser().resolve()
        self._path = default_registry_path(self._bundles_dir)
        self._records: dict[str, dict[str, Any]] = {}
        self.reload()

    @property
    def bundles_dir(self) -> Path:
        return self._bundles_dir

    def reload(self) -> None:
        if not self._path.is_file():
            self._records = {}
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            bundles = data.get("bundles") if isinstance(data, dict) else {}
            self._records = bundles if isinstance(bundles, dict) else {}
        except (OSError, json.JSONDecodeError):
            self._records = {}

    def save(self) -> None:
        self._bundles_dir.mkdir(parents=True, exist_ok=True)
        payload = {"schema_version": 1, "bundles": self._records}
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)

    def get(self, source_path: str) -> dict[str, Any] | None:
        key = str(Path(source_path).expanduser().resolve())
        rec = self._records.get(key)
        return dict(rec) if isinstance(rec, dict) else None

    def all_records(self) -> list[dict[str, Any]]:
        return [dict(v) for v in self._records.values() if isinstance(v, dict)]

    def upsert(
        self,
        spec: DshBundleSpec,
        *,
        package_spec: str = "",
        install_dir: str = "",
        install_cmd: str = "",
        registry_url: str = "",
        audit: dict[str, Any] | None = None,
        trusted: bool | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        key = spec.source_path
        existing = self._records.get(key) or {}
        meta = extract_bundle_metadata(spec)

        prev_components = (
            existing.get("components") if isinstance(existing.get("components"), dict) else {}
        )
        components: dict[str, dict[str, Any]] = {}
        for ent in spec.entries:
            prev = prev_components.get(ent.plugin_id) or {}
            components[ent.plugin_id] = {
                "plugin_id": ent.plugin_id,
                "entry_path": ent.entry_path,
                "enabled": bool(prev.get("enabled", True)),
                "config": dict(prev.get("config") or ent.config),
            }

        rec: dict[str, Any] = {
            "source_path": key,
            "kind": spec.kind,
            "name": meta["name"],
            "version": meta["version"],
            "description": meta["description"],
            "icon_data_url": meta["icon_data_url"],
            "readme_markdown": meta["readme_markdown"],
            "sha256": spec.sha256,
            "pinned_sha256": (
                spec.sha256 if trusted is True else str(existing.get("pinned_sha256") or "")
            ),
            "trusted": bool(trusted)
            if trusted is not None
            else bool(existing.get("trusted", False)),
            "enabled": bool(enabled)
            if enabled is not None
            else bool(existing.get("enabled", False)),
            "package_spec": package_spec or str(existing.get("package_spec") or spec.name),
            "install_dir": install_dir or str(existing.get("install_dir") or ""),
            "install_cmd": install_cmd or str(existing.get("install_cmd") or ""),
            "registry_url": registry_url or str(existing.get("registry_url") or ""),
            "audit": audit if audit is not None else existing.get("audit"),
            "components": components,
        }
        self._records[key] = rec
        self.save()
        return dict(rec)

    def set_enabled(self, source_path: str, enabled: bool) -> dict[str, Any] | None:
        key = str(Path(source_path).expanduser().resolve())
        rec = self._records.get(key)
        if not rec:
            return None
        rec["enabled"] = bool(enabled)
        self.save()
        return dict(rec)

    def set_component(
        self,
        source_path: str,
        plugin_id: str,
        *,
        enabled: bool | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        key = str(Path(source_path).expanduser().resolve())
        rec = self._records.get(key)
        if not rec:
            return None
        comps = rec.setdefault("components", {})
        comp = comps.get(plugin_id)
        if not isinstance(comp, dict):
            return None
        if enabled is not None:
            comp["enabled"] = bool(enabled)
        if config is not None:
            comp["config"] = dict(config)
        self.save()
        return dict(rec)

    def remove(self, source_path: str) -> bool:
        key = str(Path(source_path).expanduser().resolve())
        rec = self._records.pop(key, None)
        self.save()
        if not rec:
            return False
        install_dir = str(rec.get("install_dir") or "").strip()
        if install_dir:
            target = Path(install_dir).expanduser().resolve()
            try:
                target.relative_to(self._bundles_dir)
                if target.is_dir() and target != self._bundles_dir:
                    shutil.rmtree(target, ignore_errors=True)
            except ValueError:
                pass
        return True
