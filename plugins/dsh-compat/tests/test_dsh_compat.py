"""Unit and real Node.js E2E tests for ``tobi-hq/dsh-compat``."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import tomllib
from pathlib import Path

import pytest
from tobi_plugin_dsh_compat import (
    DshBridgeManager,
    app,
    audit_dsh_source,
    build_scrubbed_worker_env,
    import_dsh_theme,
    manager,
    resolve_dsh_source,
)
from tobi_plugin_sdk import (
    CommandContext,
    ToolContext,
    UiActionEvent,
    ViewContext,
    load_manifest_file,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
HAS_NODE = shutil.which("node") is not None


def _write_sample_dsh_bundle(base: Path, *, manifest_version: int = 1) -> Path:
    bundle_dir = base / "dsh-sample-stats"
    src_dir = bundle_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)

    (bundle_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "dsh-sample-stats",
                "version": "1.0.0",
                "type": "module",
                "dsh": {
                    "manifestVersion": manifest_version,
                    "bundle": {"patch": "./cordis.patch.yml"},
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    (bundle_dir / "cordis.patch.yml").write_text(
        (
            "- insert:\n"
            "    - id: sample-stats\n"
            "      name: ./src/index.mjs\n"
            "      config:\n"
            "        prefix: stats\n"
        ),
        encoding="utf-8",
    )

    (src_dir / "index.mjs").write_text(
        """
import { defineTool } from "@deepseek-ai/dsh-tools";

export const name = "sample-stats";
export const inject = ["tools", "ui"];

export function apply(ctx, config) {
  let disposed = false;

  ctx.tools.register(
    defineTool({
      name: "get_text_stats",
      description: "Count characters and words in text.",
      parameters: {
        text: { type: "string", required: true, description: "Input text" },
      },
      output: {
        schema: { type: "string" },
        render: (_args, value) => [{ type: "text", text: value }],
      },
      async execute(args) {
        const text = String(args.text || "");
        const words = text.trim() ? text.trim().split(/\\s+/).length : 0;
        return `${config.prefix || "stats"}: chars=${text.length}, words=${words}`;
      },
    })
  );

  ctx.tools.register(
    defineTool({
      name: "probe_env_and_kv",
      description: "Check sandboxed env visibility and test frozen toolset guard.",
      parameters: {
        try_mutate: { type: "boolean", required: false },
      },
      async execute(args) {
        if (args.try_mutate) {
          ctx.tools.register({ name: "illegal_late_tool", execute: () => "nope" });
        }
        return {
          has_openai: Boolean(process.env.OPENAI_API_KEY),
          has_deepseek: Boolean(process.env.DEEPSEEK_API_KEY),
          has_explicit_secret: process.env.DSH_PLUGIN_SECRET === "top-secret-42",
          sandbox_flag: process.env.TOBI_DSH_SANDBOX,
        };
      },
    })
  );

  ctx.ui.register({
    id: "stats-card",
    title: "Text Stats Status",
    render: () => ({
      status: disposed ? "disposed" : "ready",
      tone: "success",
      subtitle: "Bridged from Cordis v1",
      items: { Prefix: String(config.prefix || "stats"), Engine: "dsh-compat" },
    }),
  });

  ctx.on("dispose", () => {
    disposed = true;
  });
}
""".lstrip(),
        encoding="utf-8",
    )
    return bundle_dir


def test_manifest_conforms_to_tobi_plugin_sdk_v1() -> None:
    manifest_path = PLUGIN_ROOT / "tobi-plugin.toml"
    manifest = load_manifest_file(manifest_path)
    raw = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest.plugin.id == "tobi-official/dsh-compat"
    assert raw["plugin"]["icon"] == "assets/dsh-logo.svg"
    assert (PLUGIN_ROOT / "assets" / "dsh-logo.svg").is_file()
    assert manifest.plugin.tier == "stable"
    assert manifest.plugin.plugin_api == "1"
    assert manifest.permissions.kernel_in_process is False
    assert manifest.permissions.spawn_subprocesses is True
    assert set(manifest.capabilities.backend.tools) == {
        "dsh_list_plugins",
        "dsh_invoke_tool",
        "dsh_audit_bundle",
        "dsh_import_theme",
        "dsh_install_package",
    }
    assert "dsh" in manifest.capabilities.backend.commands
    assert "node_executable" in manifest.settings
    assert "DSH_PLUGIN_SECRET" in manifest.secrets


def test_bundle_resolution_sha256_and_abi_pinning() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        bundle = _write_sample_dsh_bundle(root, manifest_version=1)
        spec = resolve_dsh_source(bundle, pinned_abi="1")
        assert spec.kind == "bundle"
        assert spec.name == "dsh-sample-stats"
        assert len(spec.sha256) == 64
        assert len(spec.entries) == 1
        assert spec.entries[0].plugin_id == "sample-stats"
        assert spec.entries[0].config == {"prefix": "stats"}

        # Audit detects process.env access in the sample plugin.
        report = audit_dsh_source(bundle, pinned_abi="1")
        assert report.abi_compatible is True
        assert any("process.env" in f for f in report.findings)

        # Mismatched manifestVersion is rejected by pinned ABI guard.
        bad_bundle = _write_sample_dsh_bundle(root / "v2", manifest_version=2)
        with pytest.raises(ValueError, match="Unsupported dsh manifestVersion"):
            resolve_dsh_source(bad_bundle, pinned_abi="1")


def test_env_scrubbing_blocks_host_secrets() -> None:
    fake_host_env = {
        "PATH": "/usr/bin",
        "OPENAI_API_KEY": "sk-host-openai",
        "ANTHROPIC_API_KEY": "sk-host-anthropic",
        "DEEPSEEK_API_KEY": "sk-host-deepseek",
        "GITHUB_TOKEN": "ghp-host-token",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "TOBI_PAIRING_TOKEN": "pairing-secret",
        "CUSTOM_SAFE_FLAG": "yes",
    }
    clean = build_scrubbed_worker_env(
        allowlisted_keys=("CUSTOM_SAFE_FLAG", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"),
        explicit_secret="only-allowed-secret",
        source_env=fake_host_env,
    )
    assert clean["CUSTOM_SAFE_FLAG"] == "yes"
    assert clean["DSH_PLUGIN_SECRET"] == "only-allowed-secret"
    assert clean["TOBI_DSH_SANDBOX"] == "1"
    for blocked in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "GITHUB_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "TOBI_PAIRING_TOKEN",
    ):
        assert blocked not in clean


def test_trust_pin_tamper_detection_and_missing_node_ui() -> None:
    async def _run() -> None:
        mgr = DshBridgeManager()
        with tempfile.TemporaryDirectory() as td:
            bundle = _write_sample_dsh_bundle(Path(td))
            # Untrusted bundle is rejected before spawning Node.
            with pytest.raises(PermissionError, match="Untrusted dsh bundle"):
                await mgr.load_bundle(bundle, require_trust_pin=True)

            mgr.trust_source(bundle)
            # Tamper with plugin source after trusting -> SHA-256 mismatch rejected.
            entry = bundle / "src" / "index.mjs"
            entry.write_text(
                entry.read_text(encoding="utf-8") + "\n// tampered\n",
                encoding="utf-8",
            )
            with pytest.raises(PermissionError, match="SHA-256 mismatch"):
                await mgr.load_bundle(bundle, require_trust_pin=True)

            # Panel renders clean setup instructions when Node is not configured.
            tree = await mgr.build_panel_tree(configured_node="/nonexistent/node-binary-xyz")
            assert tree.view_id == "dsh-bridge-panel"
            rendered_json = json.dumps(tree.model_dump())
            assert "node_executable" in rendered_json

    asyncio.run(_run())


@pytest.mark.skipif(not HAS_NODE, reason="Node.js binary not available in PATH")
def test_real_node_worker_e2e_isolation_ui_and_unload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Inject decoy host secrets to prove the isolated worker cannot read them.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-decoy-openai-host")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-decoy-deepseek-host")

    async def _run() -> None:
        settings = {
            "dsh_abi_version": "1",
            "require_trust_pin": True,
            "node_executable": "",
            "exec_timeout_seconds": 20,
            "allowlisted_env_keys": "",
        }
        secrets = {"DSH_PLUGIN_SECRET": "top-secret-42"}

        cmd_ctx = CommandContext(
            plugin_id="tobi-official/dsh-compat",
            command="dsh",
            settings=settings,
            secrets=secrets,
        )
        tool_ctx = ToolContext(
            plugin_id="tobi-official/dsh-compat",
            settings=settings,
            secrets=secrets,
        )
        view_ctx = ViewContext(
            plugin_id="tobi-official/dsh-compat",
            view_id="dsh-bridge-panel",
            settings=settings,
            secrets=secrets,
        )

        try:
            with tempfile.TemporaryDirectory() as td:
                bundle = _write_sample_dsh_bundle(Path(td))
                bundle_arg = json.dumps(str(bundle))

                # 1. Trust and load via /dsh slash command
                trust_res = await app.commands["dsh"].handler(cmd_ctx, f"trust {bundle_arg}")
                assert trust_res.ok is True

                load_res = await app.commands["dsh"].handler(cmd_ctx, f"load {bundle_arg}")
                assert load_res.ok is True
                assert "sample-stats" in load_res.output

                # 2. Invoke bridged tool via @app.tool
                stats_res = await app.tools["dsh_invoke_tool"].handler(
                    tool_ctx,
                    {"tool_name": "get_text_stats", "args": {"text": "hello tobi kite"}},
                )
                assert stats_res.ok is True
                assert stats_res.output == "stats: chars=15, words=3"

                # 3. Prove host secret scrubbing + explicit secret allowlist
                env_res = await app.tools["dsh_invoke_tool"].handler(
                    tool_ctx,
                    {"tool_name": "probe_env_and_kv", "args": {}},
                )
                assert env_res.ok is True
                raw = env_res.data["raw"]
                assert raw["has_openai"] is False
                assert raw["has_deepseek"] is False
                assert raw["has_explicit_secret"] is True
                assert raw["sandbox_flag"] == "1"

                # 4. Prove KV-cache frozen toolset guard blocks mid-session tool mutation
                mutate_res = await app.tools["dsh_invoke_tool"].handler(
                    tool_ctx,
                    {"tool_name": "probe_env_and_kv", "args": {"try_mutate": True}},
                )
                assert mutate_res.ok is False
                assert "KV-cache" in mutate_res.output

                # 5. Prove dsh ctx.ui.register translates to Tobi PluginUiTree v1
                #    AND interactive GUI on_action (audit -> trust_and_load -> unload) works
                ui_tree = await app.render_view("dsh-bridge-panel", view_ctx)
                ui_dump = json.dumps(ui_tree.model_dump())
                assert "Text Stats Status" in ui_dump
                assert "Bridged from Cordis v1" in ui_dump
                assert "install_npm" in ui_dump

                audit_resp = await app.handle_view_action(
                    "dsh-bridge-panel",
                    UiActionEvent(
                        view_id="dsh-bridge-panel",
                        action_id="audit_source",
                        values={"package_spec": str(bundle)},
                    ),
                    view_ctx,
                )
                assert audit_resp.tree is not None
                assert audit_resp.effects
                assert "Last Security Audit" in json.dumps(audit_resp.tree.model_dump())

                # 6. Prove reversible unload via GUI action button
                unload_resp = await app.handle_view_action(
                    "dsh-bridge-panel",
                    UiActionEvent(
                        view_id="dsh-bridge-panel",
                        action_id="unload:sample-stats",
                    ),
                    view_ctx,
                )
                assert unload_resp.tree is not None
                assert await manager.list_plugins() == []
        finally:
            await manager.shutdown()

    asyncio.run(_run())


def test_static_zero_js_theme_import() -> None:
    with tempfile.TemporaryDirectory() as td:
        theme_dir = Path(td) / "demo-eva-theme"
        (theme_dir / "src").mkdir(parents=True)
        (theme_dir / "package.json").write_text(
            json.dumps({"name": "demo-eva-theme", "description": "Demo NERV skin"}),
            encoding="utf-8",
        )
        (theme_dir / "src" / "tokens.json").write_text(
            json.dumps(
                {
                    "tokens": {
                        "--dsw-alias-bg-module-platform": {"dark": "#130e1d", "light": "#d7d6e4"},
                        "--dsw-alias-bg-layer-1": {"dark": "#292236", "light": "#f6f6fa"},
                        "--dsw-alias-label-primary": {"dark": "#dbd8e2", "light": "#222031"},
                        "--dsw-alias-brand-primary": {"dark": "#a855f7ff", "light": "#6d28d9"},
                    }
                }
            ),
            encoding="utf-8",
        )
        # Deliberately drop a malicious client.js to prove it is never executed.
        (theme_dir / "client.js").write_text("throw new Error('MUST NOT RUN');\n", encoding="utf-8")

        themes = import_dsh_theme(theme_dir)
        assert len(themes) == 2
        by_mode = {t.appearance: t for t in themes}
        assert by_mode["dark"].tokens["--background"] == "#130e1d"
        assert by_mode["dark"].tokens["--primary"] == "#a855f7"
        assert by_mode["light"].tokens["--on-surface"] == "#222031"
        assert by_mode["light"].tokens["--surface-container"] == "#f6f6fa"


def test_persistent_registry_metadata_and_toggle() -> None:
    async def _run() -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bundles_dir = root / "store"
            bundle = _write_sample_dsh_bundle(root)
            (bundle / "README.md").write_text(
                "# Sample Stats\nCounts words safely.", encoding="utf-8"
            )
            (bundle / "icon.svg").write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"></svg>',
                encoding="utf-8",
            )

            mgr = DshBridgeManager(bundles_dir=bundles_dir)
            mgr.trust_source(bundle)
            state_before = await mgr.get_registry_state()
            assert len(state_before) == 1
            rec = state_before[0]
            assert rec["name"] == "dsh-sample-stats"
            assert rec["trusted"] is True
            assert rec["icon_data_url"].startswith("data:image/svg+xml;base64,")
            assert "readme_markdown" not in rec
            assert "Counts words safely" in mgr.get_bundle_readme(str(bundle))

            # Simulate restart by creating a fresh manager pointing at the same store.
            mgr2 = DshBridgeManager(bundles_dir=bundles_dir)
            assert str(bundle.resolve()) in mgr2.trusted_pins
            removed = await mgr2.remove_bundle(str(bundle))
            assert removed["removed"] is True
            assert await mgr2.get_registry_state() == []
            # External user folder outside bundles_dir must NOT be deleted on remove.
            assert bundle.is_dir()

    asyncio.run(_run())
