"""Tobi Stable Tier (`plugin_api = "1"`) entry point for ``tobi-hq/dsh-compat``.

Exposes:
  * Tools: ``dsh_list_plugins``, ``dsh_invoke_tool``, ``dsh_audit_bundle``
  * Slash command: ``/dsh`` (``status``, ``list``, ``audit``, ``trust``, ``load``, ``unload``, ``run``)
  * RPCs under ``ext.tobi-hq.dsh-compat.*``
  * Declarative UI panel: ``dsh-bridge-panel`` (``inspector_tab``) showing Node setup status,
    loaded plugins, and translated ``dsh`` UI views rendered as safe ``PluginUiTree`` v1 nodes.
"""

from __future__ import annotations

import json
import shlex
from typing import Any

from tobi_plugin_sdk import (
    CommandContext,
    CommandResult,
    PluginApp,
    PluginUiTree,
    RpcContext,
    ToolContext,
    ToolResult,
    UiActionEvent,
    UiActionResponse,
    UiEffect,
    ViewContext,
)

from .bridge import DshBridgeManager, resolve_node_binary
from .theme_import import import_dsh_theme, install_dsh_themes_to_user_dir

app = PluginApp(
    plugin_id="tobi-official/dsh-compat",
    name="DeepSeek Harness (dsh) Sandboxed Bridge",
    version="0.6.0",
)

manager = DshBridgeManager()


def _parse_allowlisted_env(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(part.strip() for part in str(raw).split(",") if part.strip())


def _extract_settings(ctx: Any) -> dict[str, Any]:
    manager.set_bridge_deepseek_api_key(ctx.get_secret("DSH_BRIDGE_DEEPSEEK_API_KEY"))
    return {
        "pinned_abi": str(ctx.get_setting("dsh_abi_version", "1")),
        "require_trust_pin": bool(ctx.get_setting("require_trust_pin", True)),
        "node_executable": str(ctx.get_setting("node_executable", "")),
        "timeout": float(ctx.get_setting("exec_timeout_seconds", 30)),
        "allowlisted_env_keys": _parse_allowlisted_env(ctx.get_setting("allowlisted_env_keys", "")),
        "explicit_secret": ctx.get_secret("DSH_PLUGIN_SECRET"),
    }


@app.tool(
    name="dsh_list_plugins",
    description="List loaded DeepSeek Harness (dsh) plugins, their bridged tools, and parameter schemas. Pass plugin_id or tool_name to inspect full JSON input_schema before calling dsh_invoke_tool.",
    input_schema={
        "type": "object",
        "properties": {
            "plugin_id": {
                "type": "string",
                "description": "Optional plugin_id filter to inspect full tool descriptions and JSON input schemas.",
            },
            "tool_name": {
                "type": "string",
                "description": "Optional tool_name filter to inspect a specific tool's full JSON input_schema.",
            },
        },
    },
)
async def dsh_list_plugins(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    cfg = _extract_settings(ctx)
    filter_pid = str(args.get("plugin_id") or "").strip() if isinstance(args, dict) else ""
    filter_tool = str(args.get("tool_name") or "").strip() if isinstance(args, dict) else ""
    plugins = await manager.list_plugins(timeout=cfg["timeout"])
    node_bin = resolve_node_binary(cfg["node_executable"])
    if not plugins:
        hint = (
            "No dsh plugins loaded yet. Run `/dsh trust <path>` then `/dsh load <path>`."
            if node_bin
            else "Node.js is not configured. Set `node_executable` in the dsh-compat plugin Settings page."
        )
        return ToolResult(
            ok=True,
            output=hint,
            data={
                "plugins": [],
                "node_configured": bool(node_bin),
                "trusted_pins": manager.trusted_pins,
            },
        )

    lines: list[str] = []
    detailed = bool(filter_pid or filter_tool)
    for p in plugins:
        pid = str(p.get("plugin_id") or "")
        if filter_pid and pid != filter_pid:
            continue
        tools = p.get("tools", [])
        if filter_tool:
            tools = [t for t in tools if str(t.get("name") or "") == filter_tool]
            if not tools:
                continue
        if detailed:
            lines.append(f"## {pid}")
            for t in tools:
                tname = str(t.get("name") or "")
                tdesc = str(t.get("description") or "").strip()
                tschema = json.dumps(t.get("input_schema") or {}, ensure_ascii=False)
                lines.append(f"- `{tname}`: {tdesc}\n  schema: {tschema}")
        else:
            sigs: list[str] = []
            for t in tools:
                tname = str(t.get("name") or "")
                sch = t.get("input_schema") if isinstance(t.get("input_schema"), dict) else {}
                props = sch.get("properties") if isinstance(sch.get("properties"), dict) else {}
                req = set(sch.get("required") or []) if isinstance(sch.get("required"), list) else set()
                if props:
                    pnames = ", ".join(f"{k}{'*' if k in req else ''}" for k in list(props.keys())[:8])
                    sigs.append(f"{tname}({pnames})")
                else:
                    sigs.append(tname)
            lines.append(f"- {pid} (tools: {', '.join(sigs) or 'none'})")
    if not detailed and lines:
        lines.append("\nTip: call dsh_list_plugins(plugin_id=...) or dsh_list_plugins(tool_name=...) to see full JSON input_schema.")
    return ToolResult(
        ok=True,
        output="\n".join(lines) or "No matching dsh plugins or tools found.",
        data={
            "plugins": plugins,
            "node_configured": bool(node_bin),
            "trusted_pins": manager.trusted_pins,
        },
    )


@app.tool(
    name="dsh_invoke_tool",
    description="Invoke a tool registered by a loaded DeepSeek Harness (dsh) plugin inside the isolated bridge worker.",
    input_schema={
        "type": "object",
        "properties": {
            "tool_name": {
                "type": "string",
                "description": "Name of the bridged dsh tool to invoke.",
            },
            "plugin_id": {
                "type": "string",
                "description": "Optional dsh plugin_id to disambiguate when multiple plugins expose the same tool.",
            },
            "args": {
                "type": "object",
                "description": "JSON arguments object forwarded to the dsh tool's execute(args) handler.",
            },
        },
        "required": ["tool_name"],
    },
)
async def dsh_invoke_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    cfg = _extract_settings(ctx)
    tool_name = str(args.get("tool_name") or "").strip()
    if not tool_name:
        return ToolResult(ok=False, output="tool_name is required")
    plugin_id = str(args.get("plugin_id") or "").strip() or None
    tool_args = args.get("args") if isinstance(args.get("args"), dict) else {}
    session_id = str(getattr(ctx, "thread_id", "") or "tobi-session")
    cwd = str(
        getattr(ctx, "workspace", "")
        or getattr(ctx, "workspace_root", "")
        or getattr(ctx, "cwd", "")
        or ""
    )

    try:
        res = await manager.invoke_tool(
            tool_name,
            tool_args,
            plugin_id=plugin_id,
            session_id=session_id,
            cwd=cwd or None,
            timeout=cfg["timeout"],
        )
    except Exception as exc:
        err_msg = str(exc)
        try:
            all_plugins = await manager.list_plugins(timeout=min(cfg["timeout"], 5.0))
            for p in all_plugins:
                if plugin_id and p.get("plugin_id") != plugin_id:
                    continue
                for t in p.get("tools", []):
                    if t.get("name") == tool_name:
                        err_msg += f"\n\nExpected schema for `{tool_name}`: {json.dumps(t.get('input_schema') or {}, ensure_ascii=False)}"
                        break
        except Exception:
            pass
        return ToolResult(ok=False, output=err_msg)

    raw_output = str(res.get("output") or "")
    max_chars = 24_000
    truncated = len(raw_output) > max_chars
    if truncated:
        raw_output = (
            raw_output[:max_chars]
            + f"\n\n... [truncated {len(raw_output) - max_chars} chars to stay within Tobi plugin RPC frame limit]"
        )
    data_out: dict[str, Any] = {
        "plugin_id": res.get("plugin_id") or plugin_id or "",
        "tool_name": tool_name,
        "truncated": truncated,
    }
    raw_val = res.get("raw")
    if raw_val is not None:
        try:
            if len(json.dumps(raw_val, ensure_ascii=False)) <= 8_000:
                data_out["raw"] = raw_val
        except Exception:
            pass

    cards: list[dict[str, Any]] = []
    if tool_name.startswith("univer_"):
        univer_file = str(tool_args.get("file") or "").strip()
        if not univer_file and isinstance(raw_val, dict):
            univer_file = str(raw_val.get("file") or raw_val.get("path") or "").strip()
        if univer_file and univer_file.endswith(".univer"):
            clean_fp = univer_file.lstrip("/")
            cards.append(
                {
                    "kind": "file_card",
                    "title": clean_fp.rsplit("/", 1)[-1],
                    "subtitle": f"Univer 文档 · {clean_fp}",
                    "path": clean_fp,
                    "icon": "table_chart",
                    "badge": "Univer",
                    "action": {
                        "type": "open_side_panel",
                        "plugin_id": "tobi-official/dsh-compat",
                        "view_id": "dsh-side-panel",
                        "params": {
                            "tab": "univer",
                            "file": clean_fp,
                            "session_id": session_id,
                        },
                    },
                }
            )

    kwargs: dict[str, Any] = {"ok": True, "output": raw_output, "data": data_out}
    if cards and "cards" in getattr(ToolResult, "model_fields", {}):
        kwargs["cards"] = cards
    return ToolResult(**kwargs)


@app.tool(
    name="dsh_audit_bundle",
    description="Inspect a local DeepSeek Harness (dsh) bundle, cordis.patch.yml, or module for ABI compatibility, SHA-256 digest, and sensitive API usage before trusting.",
    input_schema={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Local path to dsh bundle dir, package.json, cordis.patch.yml, or .mjs file.",
            },
        },
        "required": ["path"],
    },
)
async def dsh_audit_bundle(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    cfg = _extract_settings(ctx)
    raw_path = str(args.get("path") or "").strip()
    if not raw_path:
        return ToolResult(ok=False, output="path is required")
    try:
        report = manager.audit_source(raw_path, pinned_abi=cfg["pinned_abi"])
    except Exception as exc:
        return ToolResult(ok=False, output=str(exc))

    summary_lines = [
        f"Source: {report.source_path}",
        f"SHA-256: {report.sha256}",
        f"Manifest ABI: v{report.manifest_version} ({'compatible' if report.abi_compatible else 'incompatible'})",
        f"Entries: {report.entries_count}",
    ]
    if report.findings:
        summary_lines.append("Audit findings:")
        summary_lines.extend(f"  - {f}" for f in report.findings)
    else:
        summary_lines.append("Audit findings: none")

    return ToolResult(ok=True, output="\n".join(summary_lines), data=report.model_dump())


@app.tool(
    name="dsh_import_theme",
    description="Statically convert a DeepSeek Harness (dsh) theme bundle (tokens.json / *.css) into pure-data Tobi theme JSON without running any JavaScript.",
    input_schema={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Local path to a dsh theme directory, tokens.json, or theme.css.",
            },
            "appearance": {
                "type": "string",
                "enum": ["dark", "light"],
                "description": "Optional appearance filter ('dark' or 'light').",
            },
        },
        "required": ["path"],
    },
)
async def dsh_import_theme(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    del ctx
    raw_path = str(args.get("path") or "").strip()
    if not raw_path:
        return ToolResult(ok=False, output="path is required")
    appearance = str(args.get("appearance") or "").strip().lower() or None
    try:
        themes = import_dsh_theme(raw_path, appearance=appearance)
    except Exception as exc:
        return ToolResult(ok=False, output=str(exc))

    summary = "\n".join(
        f"- {t.name} [{t.appearance}] ({t.extracted_token_count} source tokens -> {len(t.tokens)} Tobi tokens)"
        for t in themes
    )
    return ToolResult(
        ok=True,
        output=summary,
        data={"themes": [t.model_dump() for t in themes]},
    )


@app.tool(
    name="dsh_install_package",
    description="Install an npm DeepSeek Harness (dsh) package into an isolated ~/.tobi/dsh-bundles directory with --omit=dev --ignore-scripts (blocking postinstall scripts) and run a static security audit.",
    input_schema={
        "type": "object",
        "properties": {
            "package_spec": {
                "type": "string",
                "description": "npm package name/version (e.g. 'dsh-browser-cdp' or 'dsh-email-reader') or local .tgz path.",
            },
        },
        "required": ["package_spec"],
    },
)
async def dsh_install_package(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    cfg = _extract_settings(ctx)
    spec = str(args.get("package_spec") or "").strip()
    if not spec:
        return ToolResult(ok=False, output="package_spec is required")
    try:
        res = await manager.install_npm_package(
            spec,
            pinned_abi=cfg["pinned_abi"],
            node_executable=cfg["node_executable"],
        )
    except Exception as exc:
        return ToolResult(ok=False, output=str(exc))

    audit = res["audit"]
    out = (
        f"Installed {spec} (--ignore-scripts) at {res['package_path']}\n"
        f"SHA-256: {audit['sha256']}\n"
        f"Findings: {len(audit['findings'])}\n"
        f"Next: run `/dsh trust {res['package_path']}` then `/dsh load {res['package_path']}`."
    )
    return ToolResult(ok=True, output=out, data=res)


@app.command(
    name="dsh",
    description="Manage sandboxed DeepSeek Harness (dsh) plugins: status | list | audit | trust | load | unload | run.",
    aliases=("dsh-compat",),
)
async def dsh_command(ctx: CommandContext, args: str | dict[str, Any] = "") -> CommandResult:
    cfg = _extract_settings(ctx)
    raw = args if isinstance(args, str) else str(args or "")
    parts = shlex.split(raw) if raw.strip() else ["status"]
    sub = parts[0].lower()
    rest = parts[1:]

    try:
        if sub == "status":
            node_bin = resolve_node_binary(cfg["node_executable"])
            plugins = await manager.list_plugins(timeout=cfg["timeout"])
            out = (
                f"dsh-compat bridge (pinned ABI v{cfg['pinned_abi']})\n"
                f"  Node binary: {node_bin or 'not configured (set node_executable in Plugin Settings)'}\n"
                f"  Worker running: {manager.is_running}\n"
                f"  Trust pin required: {cfg['require_trust_pin']}\n"
                f"  Trusted bundles: {len(manager.trusted_pins)}\n"
                f"  Loaded plugins: {len(plugins)}"
            )
            return CommandResult(
                ok=True,
                output=out,
                data={
                    "node_binary": node_bin,
                    "running": manager.is_running,
                    "loaded_count": len(plugins),
                    "trusted_count": len(manager.trusted_pins),
                },
            )

        if sub == "list":
            plugins = await manager.list_plugins(timeout=cfg["timeout"])
            if not plugins:
                return CommandResult(ok=True, output="No dsh plugins loaded.", data={"plugins": []})
            lines = [
                f"{p['plugin_id']}  tools={[t['name'] for t in p.get('tools', [])]}  sha256={p.get('sha256', '')[:12]}"
                for p in plugins
            ]
            return CommandResult(ok=True, output="\n".join(lines), data={"plugins": plugins})

        if sub == "audit":
            if not rest:
                return CommandResult(ok=False, output="Usage: /dsh audit <path>")
            report = manager.audit_source(rest[0], pinned_abi=cfg["pinned_abi"])
            return CommandResult(
                ok=True,
                output=f"sha256={report.sha256} entries={report.entries_count} findings={len(report.findings)}",
                data=report.model_dump(),
            )

        if sub == "trust":
            if not rest:
                return CommandResult(ok=False, output="Usage: /dsh trust <path>")
            spec = manager.trust_source(rest[0], pinned_abi=cfg["pinned_abi"])
            return CommandResult(
                ok=True,
                output=f"Trusted {spec.name} ({spec.source_path}) @ sha256:{spec.sha256[:16]}…",
                data=spec.model_dump(),
            )

        if sub == "load":
            if not rest:
                return CommandResult(ok=False, output="Usage: /dsh load <path>")
            res = await manager.load_bundle(
                rest[0],
                pinned_abi=cfg["pinned_abi"],
                require_trust_pin=cfg["require_trust_pin"],
                node_executable=cfg["node_executable"],
                allowlisted_env_keys=cfg["allowlisted_env_keys"],
                explicit_secret=cfg["explicit_secret"],
                timeout=cfg["timeout"],
            )
            loaded_ids = [str(item.get("plugin_id") or "") for item in res.get("loaded", []) if isinstance(item, dict)]
            return CommandResult(
                ok=True,
                output=f"Loaded dsh plugins: {', '.join(loaded_ids)}",
                data=res,
            )

        if sub == "unload":
            if not rest:
                return CommandResult(ok=False, output="Usage: /dsh unload <plugin_id>")
            res = await manager.unload_plugin(rest[0], timeout=cfg["timeout"])
            return CommandResult(
                ok=True,
                output=f"Unloaded {rest[0]}: {res.get('unloaded')}",
                data=res,
            )

        if sub == "run":
            if not rest:
                return CommandResult(ok=False, output="Usage: /dsh run <tool_name> [json_args]")
            tool_name = rest[0]
            tool_args = json.loads(" ".join(rest[1:])) if len(rest) > 1 else {}
            res = await manager.invoke_tool(tool_name, tool_args, timeout=cfg["timeout"])
            return CommandResult(ok=True, output=str(res.get("output") or ""), data=res)

        if sub == "install":
            if not rest:
                return CommandResult(ok=False, output="Usage: /dsh install <npm-package-or-tgz>")
            res = await manager.install_npm_package(
                rest[0],
                pinned_abi=cfg["pinned_abi"],
                node_executable=cfg["node_executable"],
            )
            audit = res["audit"]
            return CommandResult(
                ok=True,
                output=(
                    f"Installed {rest[0]} (--ignore-scripts) -> {res['package_path']}\n"
                    f"SHA-256: {audit['sha256'][:16]}…  findings={len(audit['findings'])}"
                ),
                data=res,
            )

        if sub == "import-theme":
            if not rest:
                return CommandResult(
                    ok=False, output="Usage: /dsh import-theme <path> [dark|light]"
                )
            appearance = rest[1].lower() if len(rest) > 1 else None
            themes = import_dsh_theme(rest[0], appearance=appearance)
            lines = [
                f"Imported {t.name} [{t.appearance}] ({t.extracted_token_count} -> {len(t.tokens)} tokens, zero JS)"
                for t in themes
            ]
            return CommandResult(
                ok=True,
                output="\n".join(lines),
                data={"themes": [t.model_dump() for t in themes]},
            )

        return CommandResult(
            ok=False,
            output="Unknown subcommand. Use: /dsh [status|list|audit|trust|load|unload|run|import-theme]",
        )
    except Exception as exc:
        return CommandResult(ok=False, output=str(exc))


@app.rpc("status")
async def rpc_status(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    del params
    cfg = _extract_settings(ctx)
    return {
        "ok": True,
        "node_binary": resolve_node_binary(cfg["node_executable"]),
        "worker_running": manager.is_running,
        "pinned_abi": cfg["pinned_abi"],
        "require_trust_pin": cfg["require_trust_pin"],
        "trusted_pins": manager.trusted_pins,
    }


@app.rpc("list")
async def rpc_list(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    del params
    cfg = _extract_settings(ctx)
    return {"ok": True, "plugins": await manager.list_plugins(timeout=cfg["timeout"])}


@app.rpc("audit")
async def rpc_audit(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    report = manager.audit_source(str(params.get("path") or ""), pinned_abi=cfg["pinned_abi"])
    return {"ok": True, "report": report.model_dump()}


@app.rpc("trust")
async def rpc_trust(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    spec = manager.trust_source(str(params.get("path") or ""), pinned_abi=cfg["pinned_abi"])
    return {"ok": True, "bundle": spec.model_dump()}


@app.rpc("load")
async def rpc_load(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    res = await manager.load_bundle(
        str(params.get("path") or ""),
        pinned_abi=cfg["pinned_abi"],
        require_trust_pin=cfg["require_trust_pin"],
        node_executable=cfg["node_executable"],
        allowlisted_env_keys=cfg["allowlisted_env_keys"],
        explicit_secret=cfg["explicit_secret"],
        timeout=cfg["timeout"],
    )
    return {
        "ok": True,
        "loaded": [
            {
                "plugin_id": str(item.get("plugin_id") or ""),
                "tools_count": len(item.get("tools", [])),
            }
            for item in res.get("loaded", [])
            if isinstance(item, dict)
        ],
    }


@app.rpc("unload")
async def rpc_unload(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    return await manager.unload_plugin(str(params.get("plugin_id") or ""), timeout=cfg["timeout"])


@app.rpc("invoke")
async def rpc_invoke(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    return await manager.invoke_tool(
        str(params.get("tool_name") or ""),
        params.get("args") if isinstance(params.get("args"), dict) else {},
        plugin_id=str(params.get("plugin_id") or "").strip() or None,
        timeout=cfg["timeout"],
    )


@app.rpc("import_theme")
async def rpc_import_theme(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    del ctx
    appearance = str(params.get("appearance") or "").strip().lower() or None
    themes = install_dsh_themes_to_user_dir(str(params.get("path") or ""), appearance=appearance)
    return {"ok": True, "themes": [t.model_dump() for t in themes]}


@app.rpc("install")
async def rpc_install(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    res = await manager.install_npm_package(
        str(params.get("package_spec") or ""),
        pinned_abi=cfg["pinned_abi"],
        node_executable=cfg["node_executable"],
        registry=str(params.get("registry") or ""),
    )
    rec = dict(res.get("record") or {})
    rec.pop("readme_markdown", None)
    return {
        "ok": True,
        "package_spec": res["package_spec"],
        "package_path": res["package_path"],
        "install_cmd": res.get("install_cmd", ""),
        "audit": res["audit"],
        "record": rec,
    }


@app.rpc("install_start")
async def rpc_install_start(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    return manager.start_install_job(
        str(params.get("package_spec") or ""),
        pinned_abi=cfg["pinned_abi"],
        node_executable=cfg["node_executable"],
        registry=str(params.get("registry") or ""),
        timeout=max(cfg["timeout"], 240.0),
    )


@app.rpc("install_status")
async def rpc_install_status(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    del ctx
    job = manager.get_install_job(str(params.get("job_id") or ""))
    res = job.get("result")
    if isinstance(res, dict) and isinstance(res.get("record"), dict):
        rec = dict(res["record"])
        rec.pop("readme_markdown", None)
        cleaned = dict(res)
        cleaned["record"] = rec
        job = dict(job)
        job["result"] = cleaned
    return job


@app.rpc("check_updates")
async def rpc_check_updates(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    del ctx
    registry = str(params.get("registry") or "").strip()
    updates = await manager.check_updates(registry=registry)
    return {"ok": True, "updates": updates}


@app.rpc("update_start")
async def rpc_update_start(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    return manager.start_update_job(
        str(params.get("source_path") or ""),
        pinned_abi=cfg["pinned_abi"],
        node_executable=cfg["node_executable"],
        registry=str(params.get("registry") or ""),
        allowlisted_env_keys=cfg["allowlisted_env_keys"],
        explicit_secret=cfg["explicit_secret"],
        timeout=max(cfg["timeout"], 240.0),
    )


@app.rpc("install_cancel")
async def rpc_install_cancel(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    del ctx
    return manager.cancel_install_job(str(params.get("job_id") or ""))


@app.rpc("registry")
async def rpc_registry(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    del params
    cfg = _extract_settings(ctx)
    await manager.restore_enabled_bundles(
        pinned_abi=cfg["pinned_abi"],
        require_trust_pin=cfg["require_trust_pin"],
        node_executable=cfg["node_executable"],
        allowlisted_env_keys=cfg["allowlisted_env_keys"],
        explicit_secret=cfg["explicit_secret"],
        timeout=cfg["timeout"],
    )
    bundles = await manager.get_registry_state(include_readme=False, timeout=cfg["timeout"])
    return {"ok": True, "bundles": bundles}


@app.rpc("readme")
async def rpc_readme(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    del ctx
    return {
        "ok": True,
        "readme_markdown": manager.get_bundle_readme(str(params.get("source_path") or "")),
    }


@app.rpc("toggle_bundle")
async def rpc_toggle_bundle(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    res = await manager.set_bundle_enabled(
        str(params.get("source_path") or ""),
        bool(params.get("enabled", False)),
        pinned_abi=cfg["pinned_abi"],
        require_trust_pin=cfg["require_trust_pin"],
        node_executable=cfg["node_executable"],
        allowlisted_env_keys=cfg["allowlisted_env_keys"],
        explicit_secret=cfg["explicit_secret"],
        timeout=cfg["timeout"],
    )
    return {
        "ok": True,
        "enabled": bool(params.get("enabled", False)),
        "loaded_count": len(res.get("loaded", [])) if isinstance(res, dict) else 0,
    }


@app.rpc("toggle_component")
async def rpc_toggle_component(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    return await manager.set_component_enabled(
        str(params.get("source_path") or ""),
        str(params.get("plugin_id") or ""),
        bool(params.get("enabled", False)),
        pinned_abi=cfg["pinned_abi"],
        require_trust_pin=cfg["require_trust_pin"],
        node_executable=cfg["node_executable"],
        allowlisted_env_keys=cfg["allowlisted_env_keys"],
        explicit_secret=cfg["explicit_secret"],
        timeout=cfg["timeout"],
    )


@app.rpc("update_config")
async def rpc_update_config(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    return await manager.update_component_config(
        str(params.get("source_path") or ""),
        str(params.get("plugin_id") or ""),
        params.get("config") if isinstance(params.get("config"), dict) else {},
        pinned_abi=cfg["pinned_abi"],
        require_trust_pin=cfg["require_trust_pin"],
        node_executable=cfg["node_executable"],
        allowlisted_env_keys=cfg["allowlisted_env_keys"],
        explicit_secret=cfg["explicit_secret"],
        timeout=cfg["timeout"],
    )


@app.rpc("remove")
async def rpc_remove(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    return await manager.remove_bundle(
        str(params.get("source_path") or ""),
        timeout=cfg["timeout"],
    )


@app.rpc("http_proxy")
async def rpc_http_proxy(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    cfg = _extract_settings(ctx)
    session_id = str(params.get("session_id") or getattr(ctx, "thread_id", "") or "")
    cwd = str(
        params.get("cwd")
        or getattr(ctx, "workspace", "")
        or getattr(ctx, "workspace_root", "")
        or ""
    )
    return await manager.http_proxy(
        method=str(params.get("method") or "GET"),
        path=str(params.get("path") or "/"),
        headers=params.get("headers") if isinstance(params.get("headers"), dict) else {},
        body=str(params.get("body") or ""),
        session_id=session_id or None,
        cwd=cwd or None,
        timeout=min(cfg["timeout"], 15.0),
    )


@app.rpc("http_proxy_chunk")
async def rpc_http_proxy_chunk(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    del ctx
    return manager.read_http_proxy_chunk(
        str(params.get("blob_id") or ""),
        offset=int(params.get("offset") or 0),
        length=int(params.get("length") or 46_000),
    )


@app.rpc("client_entries")
async def rpc_client_entries(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    del params
    cfg = _extract_settings(ctx)
    await manager.restore_enabled_bundles(
        pinned_abi=cfg["pinned_abi"],
        require_trust_pin=cfg["require_trust_pin"],
        node_executable=cfg["node_executable"],
        allowlisted_env_keys=cfg["allowlisted_env_keys"],
        explicit_secret=cfg["explicit_secret"],
        timeout=cfg["timeout"],
    )
    return {
        "ok": True,
        "entries": manager.list_client_entries(),
        "tap_assets": await manager.list_tap_index_assets(),
    }


@app.rpc("client_chunk")
async def rpc_client_chunk(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    del ctx
    return manager.read_client_chunk(
        str(params.get("source_path") or ""),
        offset=int(params.get("offset") or 0),
        length=int(params.get("length") or 24_576),
    )


@app.view(
    "dsh-bridge-panel",
    slot="inspector.tabs",
    title="dsh Bridge",
    icon="extension",
    default_pinned=False,
    order=60,
)
class DshBridgePanelView:
    def __init__(self) -> None:
        self._package_input = ""
        self._last_notice = ""
        self._last_notice_tone = "info"
        self._last_audit: dict[str, Any] | None = None

    async def render(self, ctx: ViewContext) -> PluginUiTree:
        cfg = _extract_settings(ctx)
        return await manager.build_panel_tree(
            configured_node=cfg["node_executable"],
            pinned_abi=cfg["pinned_abi"],
            require_trust_pin=cfg["require_trust_pin"],
            package_input=self._package_input,
            last_notice=self._last_notice,
            last_notice_tone=self._last_notice_tone,
            last_audit=self._last_audit,
        )

    async def on_action(self, ctx: ViewContext, event: UiActionEvent) -> UiActionResponse:
        cfg = _extract_settings(ctx)
        form = event.values if isinstance(event.values, dict) else {}
        if "package_spec" in form:
            self._package_input = str(form.get("package_spec") or "").strip()

        action_id = str(event.action_id or "").strip()
        effects: list[UiEffect] = []

        try:
            if action_id == "install_npm":
                if not self._package_input:
                    raise ValueError("Enter an npm package name or local .tgz path first.")
                res = await manager.install_npm_package(
                    self._package_input,
                    pinned_abi=cfg["pinned_abi"],
                    node_executable=cfg["node_executable"],
                )
                self._package_input = res["package_path"]
                self._last_audit = res["audit"]
                self._last_notice = (
                    f"Installed {res['package_spec']} (--ignore-scripts). "
                    "Review audit findings below, then click Trust & Load."
                )
                self._last_notice_tone = "success"
                effects.append(
                    UiEffect(
                        kind="toast", payload={"message": self._last_notice, "tone": "success"}
                    )
                )

            elif action_id == "audit_source":
                if not self._package_input:
                    raise ValueError("Enter a local dsh plugin path first.")
                report = manager.audit_source(self._package_input, pinned_abi=cfg["pinned_abi"])
                self._last_audit = report.model_dump()
                self._last_notice = (
                    f"Audited {report.entries_count} entry(s): {len(report.findings)} finding(s)."
                )
                self._last_notice_tone = "warning" if report.findings else "success"
                effects.append(
                    UiEffect(kind="toast", payload={"message": self._last_notice, "tone": "info"})
                )

            elif action_id == "trust_and_load":
                if not self._package_input:
                    raise ValueError("Enter a local dsh plugin path (or install from npm first).")
                spec = manager.trust_source(self._package_input, pinned_abi=cfg["pinned_abi"])
                res = await manager.load_bundle(
                    spec.source_path,
                    pinned_abi=cfg["pinned_abi"],
                    require_trust_pin=cfg["require_trust_pin"],
                    node_executable=cfg["node_executable"],
                    allowlisted_env_keys=cfg["allowlisted_env_keys"],
                    explicit_secret=cfg["explicit_secret"],
                    timeout=cfg["timeout"],
                )
                loaded_ids = [str(item.get("plugin_id") or "") for item in res.get("loaded", []) if isinstance(item, dict)]
                self._last_notice = f"Trusted & loaded: {', '.join(loaded_ids)}"
                self._last_notice_tone = "success"
                effects.append(
                    UiEffect(
                        kind="toast", payload={"message": self._last_notice, "tone": "success"}
                    )
                )

            elif action_id == "import_theme":
                if not self._package_input:
                    raise ValueError("Enter a local dsh theme path first.")
                themes = import_dsh_theme(self._package_input)
                names = ", ".join(t.name for t in themes)
                self._last_notice = f"Imported pure-data Tobi theme(s) (zero JS): {names}"
                self._last_notice_tone = "success"
                effects.append(
                    UiEffect(
                        kind="toast", payload={"message": self._last_notice, "tone": "success"}
                    )
                )

            elif action_id.startswith("unload:"):
                pid = action_id.split(":", 1)[1].strip()
                await manager.unload_plugin(pid, timeout=cfg["timeout"])
                self._last_notice = f"Unloaded {pid}"
                self._last_notice_tone = "info"
                effects.append(
                    UiEffect(kind="toast", payload={"message": self._last_notice, "tone": "info"})
                )

            elif action_id == "refresh":
                self._last_notice = "Refreshed bridge status."
                self._last_notice_tone = "info"

        except Exception as exc:
            self._last_notice = str(exc)
            self._last_notice_tone = "danger"
            effects.append(UiEffect(kind="toast", payload={"message": str(exc), "tone": "danger"}))

        tree = await self.render(ctx)
        return UiActionResponse(tree=tree, effects=effects)


if hasattr(app, "on_event"):

    @app.on_event("*")
    async def _forward_lifecycle_event(ctx: Any, payload: dict[str, Any]) -> None:
        event_name = str(getattr(ctx, "event", "") or "")
        if not event_name:
            return
        await manager.dispatch_lifecycle_event(event_name, payload)
