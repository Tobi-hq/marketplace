"""Host environment scrubbing, Node.js/npm discovery, and bundle path helpers."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

_SAFE_BASE_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "TZ",
)

# Host secrets that are NEVER forwarded even if accidentally listed in allowlist.
_HARD_BLOCKED_ENV_PREFIXES: tuple[str, ...] = (
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "DEEPSEEK_",
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "TOBI_PAIRING_TOKEN",
)


def build_scrubbed_worker_env(
    *,
    allowlisted_keys: tuple[str, ...] = (),
    explicit_secret: str | None = None,
    source_env: dict[str, str] | None = None,
    extra_path_dir: str | None = None,
    bridge_deepseek_api_key: str | None = None,
) -> dict[str, str]:
    """Construct a minimal, scrubbed environment for the isolated Node.js worker."""
    base = source_env if source_env is not None else dict(os.environ)
    clean: dict[str, str] = {"NODE_ENV": "production", "TOBI_DSH_SANDBOX": "1"}

    for key in _SAFE_BASE_ENV_KEYS:
        for candidate in (key, key.lower()):
            if candidate in base and base[candidate]:
                clean[key] = base[candidate]
                break

    if extra_path_dir:
        existing_path = clean.get("PATH", "")
        parts = [p for p in existing_path.split(os.pathsep) if p] if existing_path else []
        if extra_path_dir not in parts:
            clean["PATH"] = os.pathsep.join([extra_path_dir, *parts])

    for raw_key in allowlisted_keys:
        key = raw_key.strip()
        if not key:
            continue
        upper = key.upper()
        if any(upper.startswith(prefix) for prefix in _HARD_BLOCKED_ENV_PREFIXES):
            continue
        if key in base:
            clean[key] = base[key]

    if explicit_secret:
        clean["DSH_PLUGIN_SECRET"] = explicit_secret

    if bridge_deepseek_api_key:
        clean["DSH_BRIDGE_DEEPSEEK_API_KEY"] = bridge_deepseek_api_key

    return clean


def _common_node_candidates() -> list[Path]:
    """Fallback Node.js locations for GUI apps (macOS Finder/Dock strips ~/.zshrc PATH)."""
    home = Path.home()
    candidates: list[Path] = []
    if sys.platform == "win32":
        candidates.extend(
            [
                Path(r"C:\Program Files\nodejs\node.exe"),
                Path(r"C:\Program Files (x86)\nodejs\node.exe"),
                home / "AppData" / "Local" / "Programs" / "nodejs" / "node.exe",
                home / ".volta" / "bin" / "node.exe",
            ]
        )
        nvm_sym = os.environ.get("NVM_SYMLINK")
        if nvm_sym:
            candidates.append(Path(nvm_sym) / "node.exe")
        return candidates

    # macOS / Linux common locations (Homebrew Apple Silicon & Intel, Volta, asdf, mise, nvm, fnm)
    candidates.extend(
        [
            Path("/opt/homebrew/bin/node"),
            Path("/usr/local/bin/node"),
            home / ".volta" / "bin" / "node",
            home / ".asdf" / "shims" / "node",
            home / ".local" / "share" / "mise" / "shims" / "node",
            home / ".nodenv" / "shims" / "node",
        ]
    )
    nvm_root = home / ".nvm" / "versions" / "node"
    if nvm_root.is_dir():
        candidates.extend(sorted(nvm_root.glob("*/bin/node"), reverse=True))
    for fnm_root in (
        home / "Library" / "Application Support" / "fnm" / "node-versions",
        home / ".local" / "share" / "fnm" / "node-versions",
        home / ".fnm" / "node-versions",
    ):
        if fnm_root.is_dir():
            candidates.extend(sorted(fnm_root.glob("*/installation/bin/node"), reverse=True))
    return candidates


def resolve_node_binary(configured_path: str = "") -> str | None:
    """Resolve Node.js binary from plugin settings, PATH, or common OS install locations."""
    candidate = configured_path.strip()
    if candidate:
        p = Path(candidate).expanduser()
        if p.is_file():
            return str(p.resolve())
        return shutil.which(candidate)

    found = shutil.which("node")
    if found:
        return found

    for path in _common_node_candidates():
        if path.is_file() and os.access(path, os.X_OK):
            return str(path.resolve())
    return None


def resolve_npm_binary(configured_node: str = "") -> str | None:
    """Resolve npm binary alongside the configured Node.js executable or from PATH."""
    node_bin = resolve_node_binary(configured_node)
    if node_bin:
        node_dir = Path(node_bin).parent
        candidates = ("npm.cmd", "npm.exe", "npm") if sys.platform == "win32" else ("npm",)
        for name in candidates:
            p = node_dir / name
            if p.is_file():
                return str(p)
    for name in ("npm.cmd", "npm") if sys.platform == "win32" else ("npm",):
        found = shutil.which(name)
        if found:
            return found
    return None


def default_bundles_dir() -> Path:
    return Path.home() / ".tobi" / "dsh-bundles"


def _slugify_package_spec(spec: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", spec.strip()).strip("._-")
    return (cleaned or "dsh_pkg")[:80]


def _extract_installed_pkg_dir(install_root: Path) -> Path:
    pkg_json = install_root / "package.json"
    if pkg_json.is_file():
        data = json.loads(pkg_json.read_text(encoding="utf-8"))
        deps = data.get("dependencies") if isinstance(data, dict) else None
        if isinstance(deps, dict) and deps:
            pkg_name = next(iter(deps.keys()))
            candidate = install_root / "node_modules" / Path(*pkg_name.split("/"))
            if candidate.is_dir():
                return candidate
    raise FileNotFoundError(
        f"Could not locate installed dsh package under {install_root / 'node_modules'}"
    )


