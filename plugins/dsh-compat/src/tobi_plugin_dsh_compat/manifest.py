"""Pure-Python parser, SHA-256 digest calculator, and static auditor for dsh bundles.

Supports:
  1. ``dsh.bundle`` packages (directory with ``package.json`` containing
     ``dsh.manifestVersion == 1`` and ``dsh.bundle.patch`` or ``main``).
  2. Standalone ``cordis.patch.yml`` overlays (``- insert: [{id, name, config}]``).
  3. Direct ESM/CJS plugin modules (``.mjs``, ``.js``, ``.cjs``).

Zero external dependencies beyond Python stdlib + Pydantic v2 (``SdkModel``).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from tobi_plugin_sdk import SdkModel

SUPPORTED_DSH_MANIFEST_VERSIONS = ("1",)

_SENSITIVE_PATTERNS: tuple[tuple[str, str], ...] = (
    (
        r"\bprocess\.env\b",
        "Accesses process.env (blocked/scrubbed by Tobi bridge unless allowlisted)",
    ),
    (r"\bchild_process\b", "Imports child_process (can spawn subcommands outside Tobi sandbox)"),
    (r"\bnode:child_process\b", "Imports node:child_process"),
    (r"\beval\s*\(", "Uses dynamic eval()"),
    (r"\bnew\s+Function\s*\(", "Uses dynamic new Function()"),
    (r"\bfetch\s*\(", "Performs outbound network requests via fetch()"),
)


class DshPluginEntry(SdkModel):
    """Resolved single Cordis plugin entry inside a dsh bundle or patch."""

    plugin_id: str
    entry_path: str
    config: dict[str, Any] = {}


class DshBundleSpec(SdkModel):
    """Parsed DeepSeek Harness bundle/plugin specification with deterministic SHA-256."""

    source_path: str
    kind: str  # "bundle" | "patch" | "module"
    name: str
    version: str = "0.0.0"
    manifest_version: str = "1"
    sha256: str
    entries: list[DshPluginEntry] = []


class DshAuditReport(SdkModel):
    """Static security & ABI compatibility audit for a dsh bundle."""

    source_path: str
    sha256: str
    manifest_version: str
    abi_compatible: bool
    entries_count: int
    findings: list[str] = []


def _strip_yaml_comment(raw: str) -> str:
    """Strip trailing YAML ``# ...`` comments outside single/double quotes."""
    in_single = False
    in_double = False
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and in_double and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if i == 0 or raw[i - 1].isspace():
                return raw[:i].rstrip()
        i += 1
    return raw.strip()


def _parse_scalar(raw: str) -> Any:
    val = _strip_yaml_comment(raw).strip()
    if not val:
        return ""
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    if re.fullmatch(r"-?\d+\.\d+", val):
        return float(val)
    if (val.startswith("{") and val.endswith("}")) or (val.startswith("[") and val.endswith("]")):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val
    return val


def _resolve_export_target(pkg_dir: Path, pkg_data: dict[str, Any], specifier: str) -> Path | None:
    """Resolve a package specifier (``pkg`` or ``pkg/subpath``) via package.json exports/main."""
    pkg_name = str(pkg_data.get("name") or "").strip()
    if not pkg_name:
        return None

    exports = pkg_data.get("exports")
    subpath: str | None = None
    if specifier == pkg_name:
        subpath = "."
    elif specifier.startswith(f"{pkg_name}/"):
        subpath = "./" + specifier[len(pkg_name) + 1 :]
    else:
        return None

    def _pick_target(node: Any) -> str | None:
        if isinstance(node, str):
            return node
        if isinstance(node, dict):
            for key in ("import", "default", "node", "require"):
                val = node.get(key)
                if isinstance(val, str):
                    return val
                if isinstance(val, dict):
                    nested = _pick_target(val)
                    if nested:
                        return nested
        return None

    if isinstance(exports, str) and subpath == ".":
        return (pkg_dir / exports).resolve()
    if isinstance(exports, dict) and subpath in exports:
        rel = _pick_target(exports[subpath])
        if rel:
            return (pkg_dir / rel).resolve()

    if subpath == ".":
        main_rel = pkg_data.get("main")
        if isinstance(main_rel, str) and main_rel.strip():
            return (pkg_dir / main_rel).resolve()
    return None


def parse_cordis_patch_yml(
    patch_path: Path,
    *,
    pkg_dir: Path | None = None,
    pkg_data: dict[str, Any] | None = None,
) -> list[DshPluginEntry]:
    """Parse minimal ``cordis.patch.yml`` ``- insert:`` rows without PyYAML."""
    text = patch_path.read_text(encoding="utf-8")
    base_dir = patch_path.parent
    entries: list[DshPluginEntry] = []

    in_insert = False
    in_config = False
    current: dict[str, Any] | None = None
    current_config: dict[str, Any] = {}

    def _flush() -> None:
        nonlocal current, current_config
        if current is None:
            return
        raw_name = str(current.get("name") or current.get("entry") or "").strip()
        if raw_name:
            resolved_pkg = (
                _resolve_export_target(pkg_dir or base_dir, pkg_data, raw_name)
                if pkg_data is not None
                else None
            )
            if resolved_pkg is not None:
                entry_p = resolved_pkg
            else:
                entry_p = Path(raw_name)
                if not entry_p.is_absolute():
                    entry_p = (base_dir / entry_p).resolve()
            pid = str(current.get("id") or entry_p.stem).strip()
            entries.append(
                DshPluginEntry(
                    plugin_id=pid,
                    entry_path=str(entry_p),
                    config=dict(current_config),
                )
            )
        current = None
        current_config = {}

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if re.match(r"^-\s+insert\s*:\s*(#.*)?$", stripped):
            _flush()
            in_insert = True
            in_config = False
            continue

        if not in_insert:
            continue

        if indent == 0 and stripped.startswith("- "):
            _flush()
            in_insert = False
            in_config = False
            continue

        item_match = re.match(r"^-\s+([A-Za-z0-9_-]+)\s*:\s*(.*)$", stripped)
        if item_match and indent <= 6:
            _flush()
            in_config = False
            current = {item_match.group(1): _parse_scalar(item_match.group(2))}
            continue

        kv_match = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", stripped)
        if kv_match and current is not None:
            key = kv_match.group(1)
            val_raw = kv_match.group(2).strip()
            if key == "config" and not val_raw:
                in_config = True
                continue
            if in_config and indent >= 6:
                current_config[key] = _parse_scalar(val_raw)
            else:
                in_config = False
                if key == "config" and val_raw:
                    parsed = _parse_scalar(val_raw)
                    if isinstance(parsed, dict):
                        current_config.update(parsed)
                else:
                    current[key] = _parse_scalar(val_raw)

    _flush()
    return entries


def _compute_files_sha256(paths: list[Path]) -> str:
    h = hashlib.sha256()
    seen: set[Path] = set()
    for p in sorted({p.resolve() for p in paths if p.exists() and p.is_file()}):
        if p in seen:
            continue
        seen.add(p)
        h.update(p.name.encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def resolve_dsh_source(
    source_path: str | Path,
    *,
    pinned_abi: str = "1",
) -> DshBundleSpec:
    """Resolve a ``dsh.bundle`` directory, ``package.json``, ``cordis.patch.yml``, or JS module."""
    target = Path(source_path).expanduser().resolve()
    if not target.exists():
        raise FileNotFoundError(f"dsh plugin source not found: {target}")

    files_to_hash: list[Path] = []

    # Case 1: Directory with package.json or cordis.patch.yml
    if target.is_dir():
        pkg_json = target / "package.json"
        if pkg_json.is_file():
            return _resolve_package_json(pkg_json, pinned_abi=pinned_abi)
        patch_yml = target / "cordis.patch.yml"
        if patch_yml.is_file():
            return _resolve_patch_file(patch_yml, pinned_abi=pinned_abi)
        raise ValueError(
            f"Directory '{target}' has neither package.json (dsh.bundle) nor cordis.patch.yml"
        )

    # Case 2: Explicit package.json
    if target.name == "package.json":
        return _resolve_package_json(target, pinned_abi=pinned_abi)

    # Case 3: Explicit cordis.patch.yml / .yaml
    if target.suffix.lower() in (".yml", ".yaml"):
        return _resolve_patch_file(target, pinned_abi=pinned_abi)

    # Case 4: Direct ESM/CJS plugin module
    if target.suffix.lower() in (".mjs", ".js", ".cjs"):
        files_to_hash.append(target)
        return DshBundleSpec(
            source_path=str(target),
            kind="module",
            name=target.stem,
            version="0.0.0",
            manifest_version=str(pinned_abi),
            sha256=_compute_files_sha256(files_to_hash),
            entries=[DshPluginEntry(plugin_id=target.stem, entry_path=str(target))],
        )

    raise ValueError(f"Unsupported dsh plugin source type: {target.name}")


def _resolve_package_json(pkg_json: Path, *, pinned_abi: str) -> DshBundleSpec:
    data = json.loads(pkg_json.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid package.json object: {pkg_json}")

    pkg_name = str(data.get("name") or pkg_json.parent.name).strip()
    pkg_version = str(data.get("version") or "0.0.0").strip()
    dsh_block = data.get("dsh") if isinstance(data.get("dsh"), dict) else {}
    manifest_ver = str(dsh_block.get("manifestVersion", "1"))
    if manifest_ver != str(pinned_abi):
        raise ValueError(
            f"Unsupported dsh manifestVersion '{manifest_ver}' (bridge pinned to ABI '{pinned_abi}')"
        )

    files_to_hash: list[Path] = [pkg_json]
    entries: list[DshPluginEntry] = []

    bundle_cfg = dsh_block.get("bundle") if isinstance(dsh_block.get("bundle"), dict) else {}
    patch_rel = bundle_cfg.get("patch")
    if isinstance(patch_rel, str) and patch_rel.strip():
        patch_path = (pkg_json.parent / patch_rel).resolve()
        if not patch_path.is_file():
            raise FileNotFoundError(f"Referenced dsh.bundle.patch not found: {patch_path}")
        files_to_hash.append(patch_path)
        entries = parse_cordis_patch_yml(patch_path, pkg_dir=pkg_json.parent, pkg_data=data)
    elif (pkg_json.parent / "cordis.patch.yml").is_file():
        patch_path = (pkg_json.parent / "cordis.patch.yml").resolve()
        files_to_hash.append(patch_path)
        entries = parse_cordis_patch_yml(patch_path, pkg_dir=pkg_json.parent, pkg_data=data)
    else:
        main_target = _resolve_export_target(pkg_json.parent, data, pkg_name)
        if main_target is not None and main_target.is_file():
            entries = [DshPluginEntry(plugin_id=pkg_name, entry_path=str(main_target))]

    if not entries:
        raise ValueError(f"No loadable plugin entries found in {pkg_json}")

    for ent in entries:
        files_to_hash.append(Path(ent.entry_path))

    return DshBundleSpec(
        source_path=str(pkg_json.parent),
        kind="bundle",
        name=pkg_name,
        version=pkg_version,
        manifest_version=manifest_ver,
        sha256=_compute_files_sha256(files_to_hash),
        entries=entries,
    )


def _resolve_patch_file(patch_path: Path, *, pinned_abi: str) -> DshBundleSpec:
    entries = parse_cordis_patch_yml(patch_path)
    if not entries:
        raise ValueError(f"No '- insert:' plugin rows found in {patch_path}")
    files_to_hash = [patch_path, *(Path(e.entry_path) for e in entries)]
    return DshBundleSpec(
        source_path=str(patch_path),
        kind="patch",
        name=patch_path.stem,
        version="0.0.0",
        manifest_version=str(pinned_abi),
        sha256=_compute_files_sha256(files_to_hash),
        entries=entries,
    )


def audit_dsh_source(source_path: str | Path, *, pinned_abi: str = "1") -> DshAuditReport:
    """Run static ABI and security inspection on a dsh bundle before loading."""
    spec = resolve_dsh_source(source_path, pinned_abi=pinned_abi)
    findings: list[str] = []

    for ent in spec.entries:
        p = Path(ent.entry_path)
        if not p.is_file():
            findings.append(f"[{ent.plugin_id}] Missing entry file: {p}")
            continue
        code = p.read_text(encoding="utf-8", errors="ignore")
        for pat, desc in _SENSITIVE_PATTERNS:
            if re.search(pat, code):
                findings.append(f"[{ent.plugin_id}] {desc}")

    return DshAuditReport(
        source_path=spec.source_path,
        sha256=spec.sha256,
        manifest_version=spec.manifest_version,
        abi_compatible=(spec.manifest_version == str(pinned_abi)),
        entries_count=len(spec.entries),
        findings=findings,
    )
