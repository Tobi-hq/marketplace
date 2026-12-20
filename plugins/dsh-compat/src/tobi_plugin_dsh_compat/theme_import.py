"""Zero-JS static converter from DeepSeek Harness (dsh) theme bundles to Tobi theme JSON.

Security invariant:
  Never executes ``client.js`` or injects CSS/scripts into Tobi's host DOM.
  Instead, statically extracts color tokens from ``tokens.json`` or ``*.css``
  custom properties and emits pure-data Tobi theme JSON (``appearance`` + ``tokens``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
from pathlib import Path

from tobi_plugin_sdk import SdkModel

_COLOR_VAL = r"""#[0-9a-fA-F]{3,8}|rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*[0-9.]+)?\s*\)"""
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_CSS_VAR_RE = re.compile(rf"""["']?(--[A-Za-z0-9_-]+)["']?\s*:\s*["']?({_COLOR_VAL})""")
_CSS_VAR_REF_RE = re.compile(
    r"""["']?(--[A-Za-z0-9_-]+)["']?\s*:\s*["']?var\(\s*(--[A-Za-z0-9_-]+)\s*\)"""
)
_DUAL_MODE_LD_RE = re.compile(
    rf"""["']?(--[A-Za-z0-9_-]+)["']?\s*:\s*\{{\s*["']?light["']?\s*:\s*["']({_COLOR_VAL})["']\s*,\s*["']?dark["']?\s*:\s*["']({_COLOR_VAL})["']""",
    re.DOTALL,
)
_DUAL_MODE_DL_RE = re.compile(
    rf"""["']?(--[A-Za-z0-9_-]+)["']?\s*:\s*\{{\s*["']?dark["']?\s*:\s*["']({_COLOR_VAL})["']\s*,\s*["']?light["']?\s*:\s*["']({_COLOR_VAL})["']""",
    re.DOTALL,
)
_JS_PROP_COLOR_RE = re.compile(rf"""\b([a-zA-Z_][a-zA-Z0-9_]*)\s*:\s*["']({_COLOR_VAL})["']""")
_JS_VAR_PROP_REF_RE = re.compile(
    r"""["']?(--dsw-[A-Za-z0-9_-]+)["']?\s*:\s*[a-zA-Z_$][a-zA-Z0-9_$]*\.([a-zA-Z_][a-zA-Z0-9_]*)"""
)
_RGB_RE = re.compile(
    r"^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9.]+))?\s*\)$"
)
_WALLPAPER_CANDIDATE_NAMES = (
    "assets/background.jpg",
    "assets/background.jpeg",
    "assets/background.png",
    "assets/background.webp",
    "assets/default-wallpaper.webp",
    "assets/default-wallpaper.jpg",
    "assets/default-wallpaper.png",
    "assets/wallpaper.webp",
    "assets/wallpaper.jpg",
    "assets/wallpaper.png",
    "assets/bg.webp",
    "assets/bg.jpg",
    "assets/bg.png",
    "assets/cover.webp",
    "assets/cover.jpg",
    "assets/cover.png",
    "background.jpg",
    "background.png",
    "background.webp",
)


def default_user_themes_dir() -> Path:
    return Path.home() / ".tobi" / "themes"


class ImportedTobiTheme(SdkModel):
    """Single pure-data Tobi theme generated from a dsh theme package."""

    id: str = ""
    name: str
    appearance: str  # "dark" | "light"
    description: str
    source_path: str
    extracted_token_count: int
    tokens: dict[str, str]
    wallpaper_source: str | None = None
    installed_file: str | None = None


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rgb_to_hex(r: float, g: float, b: float) -> str:
    ri = max(0, min(255, round(r)))
    gi = max(0, min(255, round(g)))
    bi = max(0, min(255, round(b)))
    return f"#{ri:02x}{gi:02x}{bi:02x}"


def _blend_hex(fg_hex: str, bg_hex: str, alpha: float) -> str:
    a = max(0.0, min(1.0, alpha))
    fr, fg, fb = _hex_to_rgb(fg_hex)
    br, bg, bb = _hex_to_rgb(bg_hex)
    return _rgb_to_hex(fr * a + br * (1.0 - a), fg * a + bg * (1.0 - a), fb * a + bb * (1.0 - a))


def _luma(hex_color: str) -> float:
    r, g, b = _hex_to_rgb(hex_color)
    return 0.299 * r + 0.587 * g + 0.114 * b


def _normalize_hex(
    value: str,
    *,
    opaque: bool = False,
    composite_over: str | None = None,
) -> str | None:
    val = value.strip()
    rgb_m = _RGB_RE.fullmatch(val)
    if rgb_m:
        r, g, b = (max(0, min(255, int(rgb_m.group(i)))) for i in (1, 2, 3))
        fg = f"#{r:02x}{g:02x}{b:02x}"
        if rgb_m.group(4) is not None and composite_over:
            try:
                alpha = float(rgb_m.group(4))
            except ValueError:
                alpha = 1.0
            if 0.0 <= alpha < 1.0:
                return _blend_hex(fg, composite_over, alpha)
        return fg
    if not _HEX_COLOR_RE.fullmatch(val):
        return None
    if len(val) == 4:
        r, g, b = val[1], val[2], val[3]
        return f"#{r}{r}{g}{g}{b}{b}".lower()
    if len(val) == 9:
        if composite_over:
            alpha = int(val[7:9], 16) / 255.0
            return _blend_hex(val[:7], composite_over, alpha)
        if opaque:
            return val[:7].lower()
    return val.lower()


def _pick_first(
    raw: dict[str, str],
    candidates: tuple[str, ...],
    fallback: str,
    *,
    opaque: bool = False,
    composite_over: str | None = None,
) -> str:
    lower_map = {k.lower(): v for k, v in raw.items()}
    for key in candidates:
        val = lower_map.get(key.lower())
        if val:
            norm = _normalize_hex(val, opaque=opaque, composite_over=composite_over)
            if norm:
                return norm
    # Substring fallback for non-dsw community themes
    for key in candidates:
        needle = key.lstrip("-").lower()
        for k, v in lower_map.items():
            if needle in k:
                norm = _normalize_hex(v, opaque=opaque, composite_over=composite_over)
                if norm:
                    return norm
    return fallback


def _read_js_code_text(path: Path, *, max_total_bytes: int = 4 * 1024 * 1024) -> str:
    """Read a JS file safely, skipping huge single-line base64 media blobs."""
    if path.stat().st_size <= max_total_bytes:
        return path.read_text(encoding="utf-8", errors="ignore")
    chunks: list[str] = []
    total = 0
    with path.open("r", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if len(line) > 32_768:
                continue
            chunks.append(line)
            total += len(line)
            if total >= max_total_bytes:
                break
    return "".join(chunks)


def _extract_raw_tokens(source: Path) -> tuple[str, str, str, dict[str, dict[str, str]]]:
    """Return ``(slug_base, theme_name, description, {'dark': {...}, 'light': {...}})`` without running JS."""
    pkg_dir = source if source.is_dir() else source.parent
    slug_base = pkg_dir.name
    theme_name = pkg_dir.name
    description = f"Pure-data Tobi theme statically imported from {pkg_dir.name} (zero JS)."

    pkg_json = pkg_dir / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            if isinstance(pkg, dict):
                if pkg.get("name"):
                    pkg_name = str(pkg["name"])
                    theme_name = pkg_name
                    # Strip npm @scope/ for a clean slug base
                    slug_base = pkg_name.split("/")[-1]
                if pkg.get("description"):
                    description = str(pkg["description"])[:200]
        except json.JSONDecodeError:
            pass

    modes: dict[str, dict[str, str]] = {"dark": {}, "light": {}}

    skin_json = pkg_dir / "skin.json"
    skin_mode_hint: str | None = None
    if skin_json.is_file():
        try:
            skin = json.loads(skin_json.read_text(encoding="utf-8"))
            if isinstance(skin, dict):
                if skin.get("id") and isinstance(skin["id"], str):
                    slug_base = skin["id"]
                if skin.get("name"):
                    theme_name = str(skin["name"])
                if skin.get("description"):
                    description = str(skin["description"])[:200]
                tags = [str(t).lower() for t in (skin.get("tags") or [])]
                if "light" in tags and "dark" not in tags:
                    skin_mode_hint = "light"
                elif "dark" in tags and "light" not in tags:
                    skin_mode_hint = "dark"
                if isinstance(skin.get("accent"), str) and _normalize_hex(skin["accent"]):
                    modes[skin_mode_hint or "dark"]["--dsw-alias-brand-primary"] = skin["accent"]
        except json.JSONDecodeError:
            pass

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
    themes_sub = pkg_dir / "themes"
    if themes_sub.is_dir():
        css_candidates.extend(sorted(themes_sub.glob("*.css"))[:8])
    for cf in css_candidates:
        css_text = cf.read_text(encoding="utf-8", errors="ignore")
        for var_name, hex_val in _CSS_VAR_RE.findall(css_text):
            modes["dark"].setdefault(var_name, hex_val)

    # 3. Static read-only regex scan of bundled JS CSS literals (zero JS execution)
    if len(modes["dark"]) < 4 and len(modes["light"]) < 4:
        js_cands = [
            pkg_dir / "client.js",
            pkg_dir / "lib" / "client.js",
            pkg_dir / "lib" / "client.template.js",
            pkg_dir / "dist" / "client.js",
            pkg_dir / "index.js",
            pkg_dir / "lib" / "index.js",
            pkg_dir / "dist" / "index.js",
        ]
        dual_light: dict[str, str] = {}
        dual_dark: dict[str, str] = {}
        found_vars: dict[str, str] = {}
        all_css_vars: dict[str, str] = {}
        css_var_refs: list[tuple[str, str]] = []
        js_props: dict[str, str] = {}
        js_var_prop_refs: list[tuple[str, str]] = []

        for js_cand in js_cands:
            if not js_cand.is_file():
                continue
            js_text = _read_js_code_text(js_cand)
            for var_name, light_v, dark_v in _DUAL_MODE_LD_RE.findall(js_text):
                if var_name.startswith("--dsw-"):
                    dual_light.setdefault(var_name, light_v)
                    dual_dark.setdefault(var_name, dark_v)
            for var_name, dark_v, light_v in _DUAL_MODE_DL_RE.findall(js_text):
                if var_name.startswith("--dsw-"):
                    dual_dark.setdefault(var_name, dark_v)
                    dual_light.setdefault(var_name, light_v)
            for var_name, hex_val in _CSS_VAR_RE.findall(js_text):
                all_css_vars.setdefault(var_name, hex_val)
                if var_name.startswith("--dsw-"):
                    found_vars.setdefault(var_name, hex_val)
            for var_name, ref_name in _CSS_VAR_REF_RE.findall(js_text):
                if var_name.startswith("--dsw-"):
                    css_var_refs.append((var_name, ref_name))
            for prop_name, hex_val in _JS_PROP_COLOR_RE.findall(js_text):
                js_props.setdefault(prop_name, hex_val)
            for var_name, prop_name in _JS_VAR_PROP_REF_RE.findall(js_text):
                js_var_prop_refs.append((var_name, prop_name))

        # Resolve 1-level CSS var(--other) and JS obj.prop references
        for var_name, ref_name in css_var_refs:
            if var_name not in found_vars and ref_name in all_css_vars:
                found_vars[var_name] = all_css_vars[ref_name]
        for var_name, prop_name in js_var_prop_refs:
            if var_name not in found_vars and prop_name in js_props:
                found_vars[var_name] = js_props[prop_name]

        if dual_light or dual_dark:
            if dual_light:
                modes["light"].update(dual_light)
            if dual_dark:
                modes["dark"].update(dual_dark)
        elif found_vars:
            bg_hex = _normalize_hex(
                found_vars.get("--dsw-alias-bg-base")
                or found_vars.get("--dsw-alias-bg-module-platform")
                or "#111111",
                opaque=True,
            ) or "#111111"
            r, g, b = int(bg_hex[1:3], 16), int(bg_hex[3:5], 16), int(bg_hex[5:7], 16)
            luma = 0.299 * r + 0.587 * g + 0.114 * b
            target_mode = skin_mode_hint or ("light" if luma >= 140 else "dark")
            modes[target_mode].update(found_vars)

    return slug_base, theme_name, description, modes


_EMBEDDED_MEDIA_RE = re.compile(
    rb"data:(image/(?:png|jpeg|jpg|webp)|video/(?:mp4|webm));base64,([A-Za-z0-9+/=]{20000,68000000})"
)
_LABEL_HINT_RE = re.compile(r"""["']id["']\s*:\s*["']([^"'\n]{2,90})["']""")
_CONST_HINT_RE = re.compile(r"""\b(?:const|let|var)\s+([A-Za-z0-9_]{3,40})\s*=""")
_MP4_BRANDS = frozenset({b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"M4V ", b"qt  "})
_AVIF_BRANDS = frozenset({b"avif", b"avis", b"mif1", b"msf1"})
_SKIP_ASSET_KEYWORDS = (
    "avatar",
    "icon",
    "logo",
    "portrait",
    "sticker",
    "cursor",
    "thumb",
    "badge",
    "preview",
    "screenshot",
    "peek",
    "ring",
    "stamp",
    "intro",
)
_MAX_WALLPAPER_BYTES = 48 * 1024 * 1024
_MAX_WALLPAPERS_PER_THEME = 12


def _has_valid_wallpaper_magic(data: bytes) -> bool:
    if len(data) < 12:
        return False
    if data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff":
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if data[4:8] == b"ftyp" and data[8:12] in (_AVIF_BRANDS | _MP4_BRANDS):
        return True
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return True
    return False


def _find_local_wallpaper(target: Path) -> Path | None:
    pkg_dir = target if target.is_dir() else target.parent
    for rel in _WALLPAPER_CANDIDATE_NAMES:
        cand = pkg_dir / rel
        if cand.is_file() and cand.stat().st_size <= _MAX_WALLPAPER_BYTES:
            return cand
    return None


def _find_all_local_wallpapers(target: Path) -> list[tuple[str, Path]]:
    """Collect local image/video wallpapers from standard locations without executing JS."""
    pkg_dir = target if target.is_dir() else target.parent
    found: list[tuple[int, str, Path]] = []
    seen: set[Path] = set()

    for idx, rel in enumerate(_WALLPAPER_CANDIDATE_NAMES):
        cand = (pkg_dir / rel).resolve()
        if cand in seen or not cand.is_file():
            continue
        size = cand.stat().st_size
        if size < 16 * 1024 or size > _MAX_WALLPAPER_BYTES:
            continue
        with cand.open("rb") as fh:
            if not _has_valid_wallpaper_magic(fh.read(16)):
                continue
        seen.add(cand)
        found.append((100 - idx, cand.name, cand))

    # Also scan assets/ or wallpapers/ subdirectories for multi-wallpaper packs
    for sub_name in ("wallpapers", "assets/wallpapers", "assets"):
        sub = pkg_dir / sub_name
        if not sub.is_dir():
            continue
        for cand in sorted(sub.iterdir()):
            if not cand.is_file():
                continue
            resolved = cand.resolve()
            if resolved in seen:
                continue
            if cand.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".avif", ".mp4", ".webm"}:
                continue
            low = cand.name.lower()
            if any(bad in low for bad in _SKIP_ASSET_KEYWORDS):
                continue
            size = cand.stat().st_size
            if size < 24 * 1024 or size > _MAX_WALLPAPER_BYTES:
                continue
            with cand.open("rb") as fh:
                if not _has_valid_wallpaper_magic(fh.read(16)):
                    continue
            seen.add(resolved)
            score = 50 if any(k in low for k in ("wallpaper", "background", "bg", "cover")) else 20
            found.append((score, cand.name, resolved))

    found.sort(key=lambda item: (-item[0], item[1]))
    return [(label, path) for _, label, path in found[:_MAX_WALLPAPERS_PER_THEME]]


def _extract_all_embedded_wallpapers(
    target: Path, mode: str
) -> list[tuple[str, str, bytes]]:
    """Statically extract all inline ``data:(image|video)/...;base64,`` wallpapers (zero JS exec)."""
    pkg_dir = target if target.is_dir() else target.parent
    js_cands = [
        pkg_dir / "client.js",
        pkg_dir / "lib" / "client.js",
        pkg_dir / "dist" / "client.js",
    ]
    candidates: list[tuple[int, str, str, bytes]] = []
    seen_hashes: set[str] = set()
    want_dark = mode == "dark"

    for js_cand in js_cands:
        if not js_cand.is_file():
            continue
        try:
            raw = js_cand.read_bytes()
        except OSError:
            continue
        for m in _EMBEDDED_MEDIA_RE.finditer(raw):
            mime = m.group(1).decode("ascii").lower()
            ext = mime.split("/", 1)[1]
            if ext == "jpeg":
                ext = "jpg"
            prefix_raw = raw[max(0, m.start() - 160) : m.start()].decode("utf-8", errors="ignore")
            prefix = prefix_raw.lower()
            if any(bad in prefix for bad in _SKIP_ASSET_KEYWORDS):
                continue

            score = 10
            if "default_wallpaper" in prefix or "default-wallpaper" in prefix:
                score += 60
            elif "wallpaper" in prefix:
                score += 45
            elif "background" in prefix or "bg." in prefix or "-bg" in prefix or "_bg" in prefix:
                score += 30
            elif "cover" in prefix:
                score += 20
            if want_dark and ("dark" in prefix or "night" in prefix):
                score += 25
            elif not want_dark and ("light" in prefix or "day" in prefix):
                score += 25
            elif want_dark and ("light" in prefix or "day" in prefix):
                # Skip opposite-mode explicit wallpaper when importing a mode-specific variant
                continue
            elif not want_dark and ("dark" in prefix or "night" in prefix):
                continue
            if mime.startswith("video/"):
                # Keep video wallpapers slightly below primary static cover so default loads fast
                score -= 5

            try:
                decoded = base64.b64decode(m.group(2), validate=False)
            except Exception:
                continue
            if len(decoded) < 16 * 1024 or len(decoded) > _MAX_WALLPAPER_BYTES:
                continue
            if not _has_valid_wallpaper_magic(decoded[:16]):
                continue
            digest = hashlib.sha256(decoded).hexdigest()
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)

            label_m = _LABEL_HINT_RE.findall(prefix_raw)
            const_m = _CONST_HINT_RE.findall(prefix_raw)
            if label_m:
                label = label_m[-1].strip()[:80]
            elif const_m:
                label = const_m[-1].strip()[:80]
            else:
                label = f"wallpaper-{len(candidates) + 1}.{ext}"
            candidates.append((score, label, ext, decoded))
        if candidates:
            break

    candidates.sort(key=lambda item: -item[0])
    return [(label, ext, data) for _, label, ext, data in candidates[:_MAX_WALLPAPERS_PER_THEME]]


def _slugify_theme_id(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip().lower()).strip("-")
    return s[:64] or "dsh-theme"


def _build_tobi_tokens(raw: dict[str, str], appearance: str) -> dict[str, str]:
    is_dark = appearance == "dark"
    bg = _pick_first(
        raw,
        ("--dsw-alias-bg-base", "--dsw-alias-bg-module-platform", "--background", "--bg-base"),
        "#0b0d12" if is_dark else "#f5f5f8",
        opaque=True,
    )
    on_surface = _pick_first(
        raw,
        ("--dsw-alias-label-primary", "--on-surface", "--text-primary", "--foreground"),
        "#edeae4" if is_dark else "#1c1b29",
        opaque=True,
        composite_over=bg,
    )
    on_surface_variant = _pick_first(
        raw,
        ("--dsw-alias-label-secondary", "--dsw-alias-label-tertiary", "--text-muted"),
        "#9ca3b4" if is_dark else "#5a5869",
        opaque=True,
        composite_over=bg,
    )

    # Material 3 / Tobi Desktop surface hierarchy:
    # - Light mode: surface-container-lowest is brightest (#ffffff), while low/mid/high step
    #   gently darker/warmer than bg so sidebars, cards, and inputs stay clearly separated
    #   (never flat blinding #ffffff everywhere!).
    # - Dark mode: low/mid/high step gently lighter than bg.
    surface_lowest = "#ffffff" if not is_dark else _blend_hex("#000000", bg, 0.20)
    surface_low = _pick_first(
        raw,
        ("--dsw-specific-sidebar-fill", "--dsw-alias-bg-module-platform", "--surface-low"),
        _blend_hex(on_surface, bg, 0.04 if not is_dark else 0.05),
        opaque=True,
        composite_over=bg,
    )
    surface_mid = _pick_first(
        raw,
        ("--dsw-alias-bg-layer-1", "--surface", "--panel"),
        _blend_hex(on_surface, bg, 0.06 if not is_dark else 0.08),
        opaque=True,
        composite_over=bg,
    )
    surface_high = _pick_first(
        raw,
        ("--dsw-alias-bg-layer-3", "--dsw-alias-bg-layer-2", "--dsw-specific-input-major", "--surface-high"),
        _blend_hex(on_surface, bg, 0.10 if not is_dark else 0.12),
        opaque=True,
        composite_over=bg,
    )

    # Guard against DSH light themes that set bg-layer-1/2/3 all to #ffffff:
    # step them gently from bg toward on_surface so cards/sidebars never wash out.
    if not is_dark:
        if surface_low == "#ffffff" or surface_low == bg:
            surface_low = _blend_hex(on_surface, bg, 0.035)
        if surface_mid == "#ffffff" or surface_mid == bg:
            surface_mid = _blend_hex(on_surface, bg, 0.055)
        if surface_high == "#ffffff" or surface_high == surface_mid:
            surface_high = _blend_hex(on_surface, bg, 0.085)
    else:
        if surface_low == bg:
            surface_low = _blend_hex(on_surface, bg, 0.04)
        if surface_mid == bg or surface_mid == surface_low:
            surface_mid = _blend_hex(on_surface, bg, 0.07)
        if surface_high == bg or surface_high == surface_mid:
            surface_high = _blend_hex(on_surface, bg, 0.11)

    surface_highest = _blend_hex(on_surface, bg, 0.12 if not is_dark else 0.15)

    primary = _pick_first(
        raw,
        ("--dsw-alias-brand-primary", "--dsw-alias-accent", "--primary", "--accent"),
        "#f59e0b" if is_dark else "#4f46e5",
        opaque=True,
        composite_over=bg,
    )
    # Guard against primary collapsing into background (e.g. mixed light/dark CSS bundles)
    if abs(_luma(primary) - _luma(bg)) < 25:
        primary = _pick_first(
            raw,
            ("--dsw-alias-accent", "--dsw-alias-trajectory-accent", "--accent"),
            "#f59e0b" if is_dark else "#4f46e5",
            opaque=True,
            composite_over=bg,
        )
    on_primary = "#0b0d12" if _luma(primary) >= 150 else "#ffffff"

    secondary = _pick_first(
        raw,
        ("--dsw-alias-brand-secondary", "--secondary"),
        "#a3b3cc" if is_dark else "#64748b",
        opaque=True,
        composite_over=bg,
    )
    error = _pick_first(
        raw,
        ("--dsw-alias-state-error", "--dsw-alias-danger", "--error", "--danger"),
        "#f87171" if is_dark else "#dc2626",
        opaque=True,
        composite_over=bg,
    )

    # Composite rgba borders over bg so borders & hairlines stay crisp and subtle
    outline = _pick_first(
        raw,
        ("--dsw-alias-border-l4", "--dsw-alias-border-l3", "--outline", "--border"),
        _blend_hex(on_surface, bg, 0.32 if not is_dark else 0.28),
        opaque=True,
        composite_over=bg,
    )
    outline_variant = _pick_first(
        raw,
        ("--dsw-alias-border-l2", "--dsw-alias-border-l1", "--outline-variant"),
        _blend_hex(on_surface, bg, 0.13 if not is_dark else 0.14),
        opaque=True,
        composite_over=bg,
    )
    hairline = _pick_first(
        raw,
        ("--dsw-alias-border-l1", "--dsw-alias-border-l2", "--hairline"),
        _blend_hex(on_surface, bg, 0.09 if not is_dark else 0.10),
        opaque=True,
        composite_over=bg,
    )
    # Ensure hairline & outline-variant never vanish into bg or surface_mid
    if abs(_luma(outline_variant) - _luma(bg)) < 12:
        outline_variant = _blend_hex(on_surface, bg, 0.13)
    if abs(_luma(hairline) - _luma(bg)) < 9:
        hairline = _blend_hex(on_surface, bg, 0.09)

    return {
        "--primary": primary,
        "--on-primary": on_primary,
        "--secondary": secondary,
        "--error": error,
        "--background": bg,
        "--on-background": on_surface,
        "--surface": bg,
        "--surface-bright": "#ffffff" if not is_dark else surface_highest,
        "--surface-container-lowest": surface_lowest,
        "--surface-container-low": surface_low,
        "--surface-container": surface_mid,
        "--surface-container-high": surface_high,
        "--surface-container-highest": surface_highest,
        "--on-surface": on_surface,
        "--on-surface-variant": on_surface_variant,
        "--outline": outline,
        "--outline-variant": outline_variant,
        "--hairline": hairline,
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

    slug_base, theme_name, description, modes = _extract_raw_tokens(target)
    wallpaper_src = _find_local_wallpaper(target)
    available = [m for m in ("dark", "light") if modes[m]]
    if not available and wallpaper_src is not None:
        # Pure wallpaper-only skin (e.g. dsh-wallpaper-bgglass)
        modes["dark"]["--background"] = "#0f1117"
        available = ["dark"]
    if not available:
        raise ValueError(
            f"No static color tokens (tokens.json or *.css hex vars) found in {target}"
        )

    selected = (
        [appearance] if appearance in ("dark", "light") and modes.get(appearance) else available
    )
    clean_base = re.sub(r"^dsh-", "", _slugify_theme_id(slug_base)) or "theme"
    results: list[ImportedTobiTheme] = []
    for mode in selected:
        raw = modes[mode]
        suffix = f" ({mode})" if len(selected) > 1 else ""
        display_name = f"{theme_name}{suffix}"
        slug = _slugify_theme_id(
            f"dsh-{clean_base}-{mode}" if len(selected) > 1 else f"dsh-{clean_base}"
        )
        results.append(
            ImportedTobiTheme(
                id=slug,
                name=display_name,
                appearance=mode,
                description=description,
                source_path=str(target),
                extracted_token_count=len(raw),
                tokens=_build_tobi_tokens(raw, mode),
                wallpaper_source=str(wallpaper_src) if wallpaper_src else None,
            )
        )
    return results


_USER_FONT_TOKEN_KEYS = ("--ui-code-font", "--ui-font-size", "--ui-font-scale")


def has_installed_dsh_themes(
    source_path: str | Path,
    *,
    user_themes_dir: Path | None = None,
) -> bool:
    """Return True if at least one theme from ``source_path`` is already registered in ``~/.tobi/themes/``."""
    out_dir = (user_themes_dir or default_user_themes_dir()).expanduser().resolve()
    if not out_dir.is_dir():
        return False
    try:
        themes = import_dsh_theme(source_path)
    except Exception:
        return False
    return any((out_dir / f"{(t.id or _slugify_theme_id(t.name))}.json").is_file() for t in themes)


def install_dsh_themes_to_user_dir(
    source_path: str | Path,
    *,
    appearance: str | None = None,
    user_themes_dir: Path | None = None,
    preserve_user_edits: bool = True,
) -> list[ImportedTobiTheme]:
    """Extract pure-data themes (and optional local wallpapers) into ``~/.tobi/themes/``.

    When ``preserve_user_edits`` is True and ``<slug>.json`` already exists, updates
    tokens & bundled wallpapers in-place while preserving the user's custom name,
    font tokens, wallpaper display preferences, and any user-added custom wallpapers.
    """
    themes = import_dsh_theme(source_path, appearance=appearance)
    out_dir = (user_themes_dir or default_user_themes_dir()).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    installed: list[ImportedTobiTheme] = []
    for t in themes:
        slug = t.id or _slugify_theme_id(t.name)
        theme_file = out_dir / f"{slug}.json"
        existing: dict[str, object] = {}
        if preserve_user_edits and theme_file.is_file():
            try:
                loaded = json.loads(theme_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}

        merged_tokens = dict(t.tokens)
        existing_tokens = existing.get("tokens")
        if isinstance(existing_tokens, dict):
            for fk in _USER_FONT_TOKEN_KEYS:
                if isinstance(existing_tokens.get(fk), str) and existing_tokens[fk].strip():
                    merged_tokens[fk] = existing_tokens[fk]

        payload: dict[str, object] = {
            "id": slug,
            "name": str(existing.get("name") or t.name),
            "appearance": t.appearance,
            "description": t.description,
            "tokens": merged_tokens,
        }
        wallpaper_entries: list[dict[str, str]] = []
        assets_dir = out_dir / "assets"
        local_wps = _find_all_local_wallpapers(Path(t.source_path))
        if local_wps:
            assets_dir.mkdir(parents=True, exist_ok=True)
            for idx, (label, wp_src) in enumerate(local_wps):
                wp_name = (
                    f"{slug}-{idx}{wp_src.suffix.lower()}"
                    if len(local_wps) > 1
                    else f"{slug}{wp_src.suffix.lower()}"
                )
                shutil.copy2(wp_src, assets_dir / wp_name)
                wallpaper_entries.append({"file": f"assets/{wp_name}", "label": label})
        else:
            embedded_list = _extract_all_embedded_wallpapers(Path(t.source_path), t.appearance)
            if embedded_list:
                assets_dir.mkdir(parents=True, exist_ok=True)
                for idx, (label, wp_ext, wp_bytes) in enumerate(embedded_list):
                    wp_name = (
                        f"{slug}-{idx}.{wp_ext}" if len(embedded_list) > 1 else f"{slug}.{wp_ext}"
                    )
                    (assets_dir / wp_name).write_bytes(wp_bytes)
                    wallpaper_entries.append({"file": f"assets/{wp_name}", "label": label})

        # Preserve any user-added custom wallpapers not generated by this slug
        existing_wps = existing.get("wallpapers")
        if isinstance(existing_wps, list):
            new_files = {w["file"] for w in wallpaper_entries}
            auto_prefixes = (f"assets/{slug}-", f"assets/{slug}.")
            for item in existing_wps:
                if not isinstance(item, dict):
                    continue
                rel_f = str(item.get("file") or "").strip()
                if not rel_f or rel_f in new_files:
                    continue
                if rel_f.startswith(auto_prefixes):
                    # Stale old bundled wallpaper from previous version: clean up
                    stale = (out_dir / rel_f).resolve()
                    if stale.is_file() and str(stale).startswith(str(out_dir)):
                        stale.unlink(missing_ok=True)
                    continue
                # User-added custom wallpaper: keep if still present on disk
                user_wp = (out_dir / rel_f).resolve()
                if user_wp.is_file() and str(user_wp).startswith(str(out_dir)):
                    wallpaper_entries.append(
                        {"file": rel_f, "label": str(item.get("label") or user_wp.name)}
                    )
                    new_files.add(rel_f)

        if wallpaper_entries:
            default_opacity = 0.22 if t.appearance == "dark" else 0.16
            wp_opacity = (
                existing["opacity"]
                if isinstance(existing.get("opacity"), (int, float))
                else default_opacity
            )
            wp_blur = existing["blur"] if isinstance(existing.get("blur"), int) else 4
            wp_glass = existing["glass"] if isinstance(existing.get("glass"), bool) else True
            rot_mode = (
                existing["rotation_mode"]
                if existing.get("rotation_mode") in ("fixed", "sequential", "random")
                else "fixed"
            )
            rot_min = (
                existing["rotation_minutes"]
                if isinstance(existing.get("rotation_minutes"), int)
                else 30
            )
            raw_idx = existing.get("active_wallpaper_index", 0)
            active_idx = raw_idx if isinstance(raw_idx, int) and 0 <= raw_idx < len(wallpaper_entries) else 0

            payload["wallpapers"] = wallpaper_entries
            payload["active_wallpaper_index"] = active_idx
            payload["rotation_mode"] = rot_mode
            payload["rotation_minutes"] = rot_min
            payload["opacity"] = wp_opacity
            payload["blur"] = wp_blur
            payload["glass"] = wp_glass
            # Legacy single-wallpaper mirror for older Tobi builds
            payload["wallpaper"] = {
                "file": wallpaper_entries[active_idx]["file"],
                "opacity": wp_opacity,
                "blur": wp_blur,
                "glass": wp_glass,
            }
        theme_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        installed.append(t.model_copy(update={"id": slug, "installed_file": str(theme_file)}))
    return installed


def remove_dsh_user_themes(
    theme_slugs: list[str],
    *,
    user_themes_dir: Path | None = None,
) -> list[str]:
    """Delete previously installed user theme JSON files and associated wallpaper assets."""
    out_dir = (user_themes_dir or default_user_themes_dir()).expanduser().resolve()
    removed: list[str] = []
    for raw_slug in theme_slugs:
        slug = _slugify_theme_id(str(raw_slug or ""))
        if not slug:
            continue
        tf = out_dir / f"{slug}.json"
        if tf.is_file():
            try:
                data = json.loads(tf.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    files_to_clean: list[str] = []
                    wp = data.get("wallpaper")
                    if isinstance(wp, dict) and isinstance(wp.get("file"), str):
                        files_to_clean.append(wp["file"])
                    wps = data.get("wallpapers")
                    if isinstance(wps, list):
                        for item in wps:
                            if isinstance(item, dict) and isinstance(item.get("file"), str):
                                files_to_clean.append(item["file"])
                    for rel_f in set(files_to_clean):
                        wp_path = (out_dir / rel_f).resolve()
                        if wp_path.is_file() and str(wp_path).startswith(str(out_dir)):
                            wp_path.unlink(missing_ok=True)
            except Exception:
                pass
            tf.unlink(missing_ok=True)
            removed.append(slug)
    return removed
