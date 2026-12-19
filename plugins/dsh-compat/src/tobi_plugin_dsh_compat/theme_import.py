"""Zero-JS static converter from DeepSeek Harness (dsh) theme bundles to Tobi theme JSON.

Security invariant:
  Never executes ``client.js`` or injects CSS/scripts into Tobi's host DOM.
  Instead, statically extracts color tokens from ``tokens.json`` or ``*.css``
  custom properties and emits pure-data Tobi theme JSON (``appearance`` + ``tokens``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from tobi_plugin_sdk import SdkModel

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_CSS_VAR_RE = re.compile(r"(--[A-Za-z0-9_-]+)\s*:\s*(#[0-9a-fA-F]{3,8})\b")


class ImportedTobiTheme(SdkModel):
    """Single pure-data Tobi theme generated from a dsh theme package."""

    name: str
    appearance: str  # "dark" | "light"
    description: str
    source_path: str
    extracted_token_count: int
    tokens: dict[str, str]


def _normalize_hex(value: str, *, opaque: bool = False) -> str | None:
    val = value.strip()
    if not _HEX_COLOR_RE.fullmatch(val):
        return None
    if len(val) == 4:
        r, g, b = val[1], val[2], val[3]
        return f"#{r}{r}{g}{g}{b}{b}".lower()
    if len(val) == 9 and opaque:
        return val[:7].lower()
    return val.lower()


def _pick_first(
    raw: dict[str, str],
    candidates: tuple[str, ...],
    fallback: str,
    *,
    opaque: bool = False,
) -> str:
    lower_map = {k.lower(): v for k, v in raw.items()}
    for key in candidates:
        val = lower_map.get(key.lower())
        if val:
            norm = _normalize_hex(val, opaque=opaque)
            if norm:
                return norm
    # Substring fallback for non-dsw community themes
    for key in candidates:
        needle = key.lstrip("-").lower()
        for k, v in lower_map.items():
            if needle in k:
                norm = _normalize_hex(v, opaque=opaque)
                if norm:
                    return norm
    return fallback


def _extract_raw_tokens(source: Path) -> tuple[str, str, dict[str, dict[str, str]]]:
    """Return ``(theme_name, description, {'dark': {...}, 'light': {...}})`` without running JS."""
    pkg_dir = source if source.is_dir() else source.parent
    theme_name = pkg_dir.name
    description = f"Pure-data Tobi theme statically imported from {pkg_dir.name} (zero JS)."

    pkg_json = pkg_dir / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            if isinstance(pkg, dict):
                theme_name = str(pkg.get("name") or theme_name)
                if pkg.get("description"):
                    description = str(pkg["description"])[:200]
        except json.JSONDecodeError:
            pass

    modes: dict[str, dict[str, str]] = {"dark": {}, "light": {}}

    # 1. Prefer structured tokens.json (e.g. src/tokens.json or tokens.json)
    token_files = [
        p
        for p in (
            source if source.is_file() and source.suffix == ".json" else None,
            pkg_dir / "tokens.json",
            pkg_dir / "src" / "tokens.json",
        )
        if p is not None and p.is_file()
    ]
    for tf in token_files:
        try:
            data = json.loads(tf.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        tok_dict = data.get("tokens") if isinstance(data, dict) else None
        if not isinstance(tok_dict, dict):
            tok_dict = data if isinstance(data, dict) else {}
        for var_name, entry in tok_dict.items():
            if not isinstance(var_name, str):
                continue
            if isinstance(entry, dict):
                if isinstance(entry.get("dark"), str):
                    modes["dark"][var_name] = entry["dark"]
                if isinstance(entry.get("light"), str):
                    modes["light"][var_name] = entry["light"]
            elif isinstance(entry, str) and _HEX_COLOR_RE.fullmatch(entry.strip()):
                modes["dark"][var_name] = entry.strip()

    # 2. Supplement from static CSS custom properties (*.css)
    css_candidates = [
        p
        for p in (
            source if source.is_file() and source.suffix == ".css" else None,
            pkg_dir / "theme.css",
            pkg_dir / "src" / "theme.css",
        )
        if p is not None and p.is_file()
    ]
    for cf in css_candidates:
        css_text = cf.read_text(encoding="utf-8", errors="ignore")
        for var_name, hex_val in _CSS_VAR_RE.findall(css_text):
            modes["dark"].setdefault(var_name, hex_val)

    return theme_name, description, modes


def _build_tobi_tokens(raw: dict[str, str], appearance: str) -> dict[str, str]:
    is_dark = appearance == "dark"
    bg = _pick_first(
        raw,
        ("--dsw-alias-bg-module-platform", "--dsw-alias-bg-base", "--background", "--bg-base"),
        "#0b0d12" if is_dark else "#f5f5f8",
        opaque=True,
    )
    surface_low = _pick_first(
        raw,
        ("--dsw-alias-bg-layer-2", "--dsw-specific-sidebar-fill", "--surface-low"),
        "#11141c" if is_dark else "#f1f1f7",
        opaque=True,
    )
    surface_mid = _pick_first(
        raw,
        ("--dsw-alias-bg-layer-1", "--surface", "--panel"),
        "#161b25" if is_dark else "#f6f6fa",
        opaque=True,
    )
    surface_high = _pick_first(
        raw,
        ("--dsw-alias-bg-layer-3", "--dsw-specific-input-major", "--surface-high"),
        "#1d2330" if is_dark else "#e6e5f0",
        opaque=True,
    )
    on_surface = _pick_first(
        raw,
        ("--dsw-alias-label-primary", "--on-surface", "--text-primary", "--foreground"),
        "#edeae4" if is_dark else "#1c1b29",
        opaque=True,
    )
    on_surface_variant = _pick_first(
        raw,
        ("--dsw-alias-label-secondary", "--dsw-alias-label-tertiary", "--text-muted"),
        "#9ca3b4" if is_dark else "#4b4960",
        opaque=True,
    )
    primary = _pick_first(
        raw,
        ("--dsw-alias-brand-primary", "--dsw-alias-accent", "--primary", "--accent"),
        "#f59e0b" if is_dark else "#4f46e5",
        opaque=True,
    )
    secondary = _pick_first(
        raw,
        ("--dsw-alias-brand-secondary", "--secondary"),
        "#a3b3cc" if is_dark else "#64748b",
        opaque=True,
    )
    error = _pick_first(
        raw,
        ("--dsw-alias-state-error", "--dsw-alias-danger", "--error", "--danger"),
        "#f87171" if is_dark else "#dc2626",
        opaque=True,
    )
    outline = _pick_first(
        raw,
        ("--dsw-alias-border-l4", "--dsw-alias-border-l3", "--outline", "--border"),
        "#646d82" if is_dark else "#94a3b8",
        opaque=True,
    )

    return {
        "--primary": primary,
        "--on-primary": "#0b0d12" if is_dark else "#ffffff",
        "--secondary": secondary,
        "--error": error,
        "--background": bg,
        "--on-background": on_surface,
        "--surface": bg,
        "--surface-container-low": surface_low,
        "--surface-container": surface_mid,
        "--surface-container-high": surface_high,
        "--on-surface": on_surface,
        "--on-surface-variant": on_surface_variant,
        "--outline": outline,
        "--outline-variant": surface_high,
        "--hairline": surface_high,
        "--radius-sm": "6px",
        "--radius-md": "10px",
        "--radius-lg": "14px",
    }


def import_dsh_theme(
    source_path: str | Path,
    *,
    appearance: str | None = None,
) -> list[ImportedTobiTheme]:
    """Statically convert a dsh theme package into pure-data Tobi theme JSON(s)."""
    target = Path(source_path).expanduser().resolve()
    if not target.exists():
        raise FileNotFoundError(f"dsh theme source not found: {target}")

    theme_name, description, modes = _extract_raw_tokens(target)
    available = [m for m in ("dark", "light") if modes[m]]
    if not available:
        raise ValueError(
            f"No static color tokens (tokens.json or *.css hex vars) found in {target}"
        )

    selected = (
        [appearance] if appearance in ("dark", "light") and modes.get(appearance) else available
    )
    results: list[ImportedTobiTheme] = []
    for mode in selected:
        raw = modes[mode]
        suffix = f" ({mode})" if len(selected) > 1 else ""
        results.append(
            ImportedTobiTheme(
                name=f"{theme_name}{suffix}",
                appearance=mode,
                description=description,
                source_path=str(target),
                extracted_token_count=len(raw),
                tokens=_build_tobi_tokens(raw, mode),
            )
        )
    return results
