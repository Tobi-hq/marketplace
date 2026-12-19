"""Validate and generate ``index.json`` for the Tobi Official Plugin Marketplace."""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REPO_URL = "https://github.com/Tobi-hq/marketplace.git"
DEFAULT_COMMIT = "0" * 40


def _git_head_commit(subdir: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(ROOT), "log", "-n", "1", "--format=%H", "--", subdir],
        capture_output=True,
        text=True,
    )
    sha = (res.stdout or "").strip().lower()
    if len(sha) == 40:
        return sha
    head = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    )
    h = (head.stdout or "").strip().lower()
    return h if len(h) == 40 else DEFAULT_COMMIT


def _lf_sha256(path: Path) -> str:
    normalized = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(normalized).hexdigest().lower()


def _extract_capabilities(man: dict[str, Any]) -> list[str]:
    caps = man.get("capabilities") or {}
    found: list[str] = []
    for key in (
        "backend",
        "sandbox",
        "frontend",
        "skills",
        "themes",
        "providers",
        "triggers",
        "sinks",
        "mentions",
    ):
        if caps.get(key):
            found.append(key)
    return found


DEFAULT_TAGS: dict[str, list[str]] = {
    "tobi-official/web-search": ["search", "fetch", "web", "deepseek"],
    "tobi-official/chatgpt-subscription": [
        "chatgpt",
        "codex",
        "openai",
        "oauth",
        "subscription",
        "provider",
    ],
    "tobi-official/instaade": [
        "instabox",
        "instaade",
        "sandbox",
        "cloud",
        "pty",
        "port-forward",
    ],
    "tobi-official/dsh-compat": [
        "dsh",
        "deepseek",
        "deepseek-harness",
        "cordis",
        "bridge",
        "compat",
        "sandbox",
    ],
}


def build_index_data(
    *, pin_commit: str | None = None, existing_index: dict[str, Any] | None = None
) -> dict[str, Any]:
    existing_plugins = {
        p.get("id"): p
        for p in (existing_index or {}).get("plugins", [])
        if isinstance(p, dict) and p.get("id")
    }
    plugins_out: list[dict[str, Any]] = []

    for manifest_path in sorted((ROOT / "plugins").glob("*/tobi-plugin.toml")):
        plugin_dir = manifest_path.parent
        subdir = plugin_dir.relative_to(ROOT).as_posix()
        raw = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        plug = raw.get("plugin") or {}
        pid = str(plug["id"]).strip()
        version = str(plug["version"]).strip()
        publisher = pid.split("/", 1)[0]
        manifest_sha = _lf_sha256(manifest_path)

        prev_entry = existing_plugins.get(pid) or {}
        prev_ver = (prev_entry.get("versions") or {}).get(version) or {}
        prev_src = prev_ver.get("source") or {}
        commit = pin_commit or str(prev_src.get("commit") or "") or _git_head_commit(subdir)

        perms = dict(raw.get("permissions") or {})
        ver_meta: dict[str, Any] = {
            "plugin_api": str(plug.get("plugin_api") or "1"),
            "tier": str(plug.get("tier") or "stable"),
            "python_requires": str(plug.get("python_requires") or ">=3.11"),
            "source": {
                "kind": "git",
                "url": REPO_URL,
                "commit": commit,
                "subdir": subdir,
            },
            "sha256_manifest": manifest_sha,
            "permissions": perms,
        }
        if raw.get("settings"):
            ver_meta["settings"] = raw["settings"]
        if raw.get("secrets"):
            ver_meta["secrets"] = raw["secrets"]
        raw_providers = (raw.get("capabilities") or {}).get("providers")
        if raw_providers:
            ver_meta["providers"] = raw_providers

        caps_list = _extract_capabilities(raw)
        raw_tags = plug.get("tags")
        if isinstance(raw_tags, list) and raw_tags:
            tags = [str(t) for t in raw_tags]
        elif prev_entry.get("tags"):
            tags = [str(t) for t in prev_entry["tags"]]
        else:
            tags = list(DEFAULT_TAGS.get(pid) or caps_list)

        entry: dict[str, Any] = {
            "id": pid,
            "name": str(plug.get("name") or pid),
            "publisher": publisher,
            "summary": str(plug.get("description") or ""),
            "license": str(plug.get("license") or "Apache-2.0"),
            "trust_tier": "official",
            "capabilities": caps_list,
            "tags": tags,
            "homepage": f"https://github.com/Tobi-hq/marketplace/tree/main/{subdir}",
            "latest": version,
            "versions": {version: ver_meta},
        }
        raw_icon = str(plug.get("icon") or "").strip()
        if raw_icon:
            entry["icon"] = raw_icon
        plugins_out.append(entry)

    updated_at = (existing_index or {}).get("updated_at") or datetime.datetime.now(
        datetime.UTC
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "schema_version": "1",
        "source_name": "Tobi Official Marketplace",
        "updated_at": updated_at,
        "plugins": plugins_out,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build or verify marketplace index.json")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify index.json matches plugins/*/tobi-plugin.toml",
    )
    parser.add_argument("--commit", default=None, help="Explicit 40-char commit SHA to pin")
    args = parser.parse_args(argv)

    index_path = ROOT / "index.json"
    existing = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else None
    built = build_index_data(pin_commit=args.commit, existing_index=existing)

    if args.check:
        if not existing:
            print("ERROR: index.json does not exist", file=sys.stderr)
            return 1
        if existing != built:
            print(
                "ERROR: index.json is out of sync with plugins/*/tobi-plugin.toml",
                file=sys.stderr,
            )
            return 1
        print(f"OK: index.json verified ({len(built['plugins'])} plugin(s))")
        return 0

    built["updated_at"] = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    index_path.write_text(json.dumps(built, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {index_path} ({len(built['plugins'])} plugin(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
