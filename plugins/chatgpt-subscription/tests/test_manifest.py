"""Manifest and isolation tests for the ChatGPT Subscription plugin."""

from __future__ import annotations

import ast
import re
import sys
import tomllib
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PLUGIN_TOML = PLUGIN_DIR / "tobi-plugin.toml"
PLUGIN_SRC = PLUGIN_DIR / "src"

PLUGIN_ID_RE = re.compile(r"^[a-z0-9-]+/[a-z0-9-]+$")
PROVIDER_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
FORBIDDEN_IMPORTS = ("tobi_harness", "tobi_core")


def _load_manifest() -> dict:
    return tomllib.loads(PLUGIN_TOML.read_text(encoding="utf-8"))


class ManifestTests(unittest.TestCase):
    def test_identity(self) -> None:
        raw = _load_manifest()
        plug = raw["plugin"]
        self.assertRegex(plug["id"], PLUGIN_ID_RE)
        self.assertEqual(plug["tier"], "stable")
        self.assertEqual(plug["plugin_api"], "1")
        self.assertEqual(plug["version"], "0.3.0")
        self.assertEqual(plug["icon"], "assets/chatgpt-logo.svg")
        icon_path = PLUGIN_DIR / plug["icon"]
        self.assertTrue(icon_path.is_file(), icon_path)
        svg = icon_path.read_text(encoding="utf-8")
        self.assertIn("<svg", svg)
        self.assertNotIn("<script", svg.lower())
        deps = plug["dependencies"]
        self.assertTrue(deps)
        for dep in deps:
            name = dep.split(">=")[0].split("<")[0].strip().lower()
            self.assertEqual(name, "tobi-plugin-sdk")

    def test_provider_contribution(self) -> None:
        raw = _load_manifest()
        providers = raw["capabilities"]["providers"]
        self.assertEqual(len(providers), 1)
        p = providers[0]
        self.assertRegex(p["provider_id"], PROVIDER_SLUG_RE)
        self.assertNotIn(p["provider_id"], {"openai", "anthropic", "gemini", "deepseek"})
        self.assertEqual(p["mode"], "native_adapter")
        self.assertEqual(p["protocol"], "openai_responses")
        self.assertEqual(p["billing_mode"], "subscription")
        self.assertEqual(p["auth_modes"], ["oauth_pkce"])
        self.assertFalse(p["requires_api_key"])
        self.assertTrue(p["supports_model_discovery"])
        self.assertEqual(p["default_api_base"], "https://chatgpt.com/backend-api/codex")
        self.assertEqual(p["default_model"], "gpt-6.3-astra")

    def test_permissions(self) -> None:
        raw = _load_manifest()
        perms = raw["permissions"]
        self.assertTrue(perms["provider_register"])
        self.assertFalse(perms["fs_read"])
        self.assertFalse(perms["fs_write"])
        self.assertFalse(perms["spawn_subprocesses"])
        self.assertFalse(perms["sandbox_exec"])
        hosts = set(perms["network_hosts"])
        self.assertIn("auth.openai.com", hosts)
        self.assertIn("chatgpt.com", hosts)

    def test_settings_schema(self) -> None:
        raw = _load_manifest()
        settings = raw["settings"]
        self.assertEqual(settings["remote_model_discovery"]["type"], "boolean")
        self.assertIs(settings["remote_model_discovery"]["default"], True)
        self.assertEqual(settings["api_base"]["type"], "string")
        self.assertEqual(settings["proxy_url"]["default"], "")
        self.assertEqual(settings["timeout_s"]["type"], "integer")
        self.assertGreaterEqual(settings["timeout_s"]["minimum"], 1)
        self.assertEqual(settings["client_version"]["default"], "1.0.0")
        self.assertEqual(settings["live_quota"]["type"], "boolean")
        self.assertIs(settings["live_quota"]["default"], True)

    def test_entrypoint_resolves_to_provider_class(self) -> None:
        raw = _load_manifest()
        entry = raw["capabilities"]["providers"][0]["entry"]
        module_path, _, class_name = entry.partition(":")
        self.assertTrue(module_path)
        self.assertTrue(class_name)
        rel = Path(*module_path.split(".")).with_suffix(".py")
        file_path = PLUGIN_SRC / rel
        self.assertTrue(file_path.is_file(), f"missing {file_path}")
        tree = ast.parse(file_path.read_text(encoding="utf-8"))
        classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        self.assertIn(class_name, classes)
        bases = [
            b.id if isinstance(b, ast.Name) else getattr(b, "attr", "")
            for b in classes[class_name].bases
        ]
        self.assertIn("ProviderPlugin", bases)


class IsolationTests(unittest.TestCase):
    def test_source_files_avoid_core_and_harness_imports(self) -> None:
        files = sorted(PLUGIN_SRC.rglob("*.py"))
        self.assertTrue(files)
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                for name in names:
                    for forbidden in FORBIDDEN_IMPORTS:
                        self.assertFalse(
                            name == forbidden or name.startswith(forbidden + "."),
                            f"{path} imports forbidden module {name}",
                        )

    def test_oauth_helper_is_sdk_and_third_party_free(self) -> None:
        path = PLUGIN_SRC / "tobi_plugin_chatgpt_subscription" / "oauth.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported.add(node.module.split(".")[0])
        self.assertNotIn("tobi_plugin_sdk", imported)
        self.assertTrue(imported <= set(sys.stdlib_module_names), imported)


if __name__ == "__main__":
    unittest.main()
