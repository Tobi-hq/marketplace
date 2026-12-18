"""Zero-dependency loader for per-language YAML locale files."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

LOCALES_DIR = Path(__file__).resolve().parents[2] / "locales"
LOCALE_FILES: dict[str, str] = {
    "en": "en.yaml",
    "zh": "zh-CN.yaml",
}


def parse_flat_yaml(text: str) -> dict[str, str]:
    """Parse a flat ``key: value`` YAML mapping (comments, single/double quotes)."""
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip()
        val = raw_val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = json.loads(val)
        elif len(val) >= 2 and val[0] == "'" and val[-1] == "'":
            val = val[1:-1].replace("''", "'")
        result[key] = val
    return result


@lru_cache(maxsize=1)
def load_locales() -> dict[str, dict[str, str]]:
    """Load all bundled ``locales/*.yaml`` dictionaries keyed by language code."""
    loaded: dict[str, dict[str, str]] = {}
    for lang, filename in LOCALE_FILES.items():
        path = LOCALES_DIR / filename
        if path.is_file():
            loaded[lang] = parse_flat_yaml(path.read_text(encoding="utf-8"))
        else:
            loaded[lang] = {}
    return loaded
