"""Manifest, icon asset, bilingual YAML locales, and WebView static checks."""

from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path

from instaade.i18n import LOCALE_FILES, LOCALES_DIR, load_locales, parse_flat_yaml

PLUGIN = Path(__file__).resolve().parents[1]


class ManifestAndI18nTests(unittest.TestCase):
    def test_manifest_and_icon_asset(self):
        raw = tomllib.loads((PLUGIN / "tobi-plugin.toml").read_text(encoding="utf-8"))
        plug = raw["plugin"]
        self.assertEqual(plug["id"], "tobi-official/instaade")
        self.assertEqual(plug["tier"], "stable")
        self.assertEqual(plug["plugin_api"], "1")
        icon_rel = plug.get("icon")
        self.assertEqual(icon_rel, "assets/instabox-logo.svg")
        icon_path = PLUGIN / icon_rel
        self.assertTrue(icon_path.is_file(), icon_rel)
        svg = icon_path.read_text(encoding="utf-8")
        self.assertIn("<svg", svg)
        self.assertNotIn("<script", svg.lower())
        self.assertLess(icon_path.stat().st_size, 256 * 1024)
        self.assertEqual(raw["capabilities"]["backend"]["rpc_namespace"], "ext.tobi-official.instaade")

    def test_bilingual_yaml_locales_parity_and_ui_coverage(self):
        for lang, filename in LOCALE_FILES.items():
            path = LOCALES_DIR / filename
            self.assertTrue(path.is_file(), f"Missing locale file for {lang}: {path}")
        locales = load_locales()
        en = locales["en"]
        zh = locales["zh"]
        self.assertGreater(len(en), 150)
        self.assertEqual(set(en.keys()), set(zh.keys()))
        for key in en:
            self.assertTrue(en[key].strip(), f"Empty en translation for {key}")
            self.assertTrue(zh[key].strip(), f"Empty zh translation for {key}")

        dist = PLUGIN / "ui_dist"
        js_files = ("i18n.js", "bridge.js", "core.js", "views.js", "topology.js", "modals.js", "app.js")
        for name in ("index.html", "styles.css", *js_files):
            self.assertTrue((dist / name).is_file(), name)

        html = (dist / "index.html").read_text(encoding="utf-8")
        for name in js_files:
            self.assertIn(f'<script src="{name}"></script>', html)
        self.assertNotIn("<script>", html)
        self.assertIn('id="btn-lang-toggle"', html)

        bridge = (dist / "bridge.js").read_text(encoding="utf-8")
        self.assertIn('RPC_PREFIX = "ext.tobi-official.instaade."', bridge)

        used_keys: set[str] = set()
        for attr_key in re.findall(r'data-i18n(?:-[a-z]+)?="([a-z0-9_]+)"', html):
            used_keys.add(attr_key)
        for name in js_files:
            code = (dist / name).read_text(encoding="utf-8")
            for call_key in re.findall(r'\bt\(\s*"([a-z0-9_]+)"', code):
                used_keys.add(call_key)
        self.assertEqual(sorted(used_keys - set(en.keys())), [])
        self.assertEqual(sorted(used_keys - set(zh.keys())), [])

    def test_parse_flat_yaml_escapes_and_comments(self):
        parsed = parse_flat_yaml(
            '# comment\n\nfoo: "hello \\"world\\""\nbar: \'it\'\'s ok\'\nbaz: plain\n'
        )
        self.assertEqual(parsed, {"foo": 'hello "world"', "bar": "it's ok", "baz": "plain"})
