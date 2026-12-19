"""Safe Tobi Declarative UI translators for bridged dsh views and the inspector panel."""

from __future__ import annotations

from typing import Any

from tobi_plugin_sdk import (
    PluginUiTree,
    UiNode,
    action_bar,
    badge,
    button,
    card,
    divider,
    empty_state,
    input_field,
    key_value,
    markdown,
    row,
    stack,
    table,
    text,
)

from .env_utils import default_bundles_dir, resolve_node_binary, resolve_npm_binary

def translate_dsh_view_to_ui_node(view: dict[str, Any]) -> UiNode:
    """Translate a bridged ``dsh`` plugin view payload into safe Tobi Declarative UI."""
    plugin_id = str(view.get("plugin_id") or "dsh")
    title = str(view.get("title") or view.get("id") or plugin_id)
    error = view.get("error")
    if error:
        return card(
            text(f"Render error: {error}", tone="danger"),
            title=f"{title} ({plugin_id})",
        )

    payload = view.get("payload") if isinstance(view.get("payload"), dict) else {}
    children: list[UiNode] = []

    status = payload.get("status")
    if status:
        children.append(
            row(
                badge(str(status), tone=str(payload.get("tone") or "info")),
                text(str(payload.get("subtitle") or ""), tone="muted"),
            )
        )

    if isinstance(payload.get("markdown"), str) and payload["markdown"].strip():
        children.append(markdown(payload["markdown"]))
    elif isinstance(payload.get("text"), str) and payload["text"].strip():
        children.append(text(payload["text"]))

    if isinstance(payload.get("items"), dict) and payload["items"]:
        children.append(key_value({str(k): str(v) for k, v in payload["items"].items()}))

    if (
        isinstance(payload.get("columns"), list)
        and isinstance(payload.get("rows"), list)
        and payload["columns"]
    ):
        cols = [str(c) for c in payload["columns"]]
        rows_data = [[str(cell) for cell in r] for r in payload["rows"] if isinstance(r, list)]
        children.append(table(cols, rows_data))

    if not children:
        children.append(text("Loaded dsh view (no visual nodes reported).", tone="muted"))

    return card(*children, title=f"{title} · {plugin_id}")



async def build_bridge_panel_tree(
manager: Any,
    *,
    configured_node: str = "",
    pinned_abi: str = "1",
    require_trust_pin: bool = True,
    package_input: str = "",
    last_notice: str = "",
    last_notice_tone: str = "info",
    last_audit: dict[str, Any] | None = None,
) -> PluginUiTree:
    """Render the interactive Tobi Declarative UI inspector panel for the dsh bridge."""
    detected_node = resolve_node_binary(configured_node)
    detected_npm = resolve_npm_binary(configured_node)
    nodes: list[UiNode] = []

    status_tone = "success" if manager.is_running else ("info" if detected_node else "warning")
    status_label = (
        f"Worker Running ({manager._node_version or 'node'})"
        if manager.is_running
        else ("Node Ready (Idle)" if detected_node else "Node.js Not Configured")
    )

    nodes.append(
        card(
            row(
                badge(status_label, tone=status_tone),
                badge(f"ABI v{pinned_abi}", tone="neutral"),
                badge("SHA-256 Pin ON" if require_trust_pin else "Trust Pin OFF", tone="info"),
                badge("--ignore-scripts", tone="success"),
            ),
            key_value(
                {
                    "Node Binary": detected_node
                    or "Not found — set node_executable in Plugin Settings",
                    "npm Binary": detected_npm or "Not found",
                    "Bundle Store": str(default_bundles_dir()),
                    "Host Env": "Scrubbed (zero host LLM/cloud keys)",
                    "Trusted Bundles": str(len(manager._trusted_pins)),
                }
            ),
            title="dsh Sandboxed Bridge",
        )
    )

    if not detected_node:
        nodes.append(
            empty_state(
                title="Configure Node.js to run dsh plugins",
                description=(
                    "This bridge never bundles a heavy Node binary. Install Node.js >= 20 "
                    "or set `node_executable` in this plugin's Settings page."
                ),
            )
        )
        return PluginUiTree(view_id="dsh-bridge-panel", title="dsh Bridge", root=stack(*nodes))

    nodes.append(
        card(
            input_field(
                "package_spec",
                label="dsh npm Package or Local Path",
                value=package_input,
                placeholder="e.g. dsh-browser-cdp, dsh-email-reader, or /path/to/plugin",
            ),
            action_bar(
                button("install_npm", "Install (npm --ignore-scripts)", variant="primary"),
                button("audit_source", "Audit", variant="secondary"),
                button("trust_and_load", "Trust & Load", variant="primary"),
                button("import_theme", "Import Theme (Zero JS)", variant="secondary"),
                button("refresh", "Refresh", variant="secondary"),
            ),
            title="Install & Manage dsh Plugins",
            subtitle="Installs into isolated ~/.tobi/dsh-bundles with postinstall scripts disabled.",
        )
    )

    if last_notice:
        nodes.append(card(text(last_notice, tone=last_notice_tone), title="Bridge Activity"))

    if isinstance(last_audit, dict) and last_audit:
        findings = last_audit.get("findings") or []
        audit_children: list[UiNode] = [
            key_value(
                {
                    "Source": str(last_audit.get("source_path") or ""),
                    "SHA-256": str(last_audit.get("sha256") or "")[:24] + "…",
                    "Entries": str(last_audit.get("entries_count") or 0),
                    "Findings": str(len(findings)),
                }
            )
        ]
        if findings:
            audit_children.append(markdown("\n".join(f"- {item}" for item in findings[:8])))
        nodes.append(card(*audit_children, title="Last Security Audit"))

    nodes.append(divider())

    plugins = await manager.list_plugins()
    if not plugins:
        nodes.append(
            empty_state(
                title="No dsh plugins loaded",
                description="Enter an npm package or local path above, or run `/dsh install <pkg>`.",
            )
        )
    else:
        rows_data = [
            [
                str(p.get("plugin_id", "")),
                str(len(p.get("tools", []))),
                str(len(p.get("commands", []))),
                str(p.get("sha256", ""))[:12] or "—",
            ]
            for p in plugins
        ]
        unload_buttons = [
            button(
                f"unload:{p.get('plugin_id', '')}",
                f"Unload {p.get('plugin_id', '')}",
                variant="danger",
            )
            for p in plugins[:6]
        ]
        nodes.append(
            card(
                table(["Plugin ID", "Tools", "Commands", "SHA-256"], rows_data),
                action_bar(*unload_buttons),
                title=f"Loaded dsh Plugins ({len(plugins)})",
            )
        )

        bridged_views = await manager.render_views()
        for v in bridged_views:
            nodes.append(translate_dsh_view_to_ui_node(v))

    return PluginUiTree(view_id="dsh-bridge-panel", title="dsh Bridge", root=stack(*nodes))

