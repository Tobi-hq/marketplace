"""Tobi Stable Tier (`plugin_api = "1"`) sandboxed bridge for DeepSeek Harness (`dsh`) plugins."""

from .bridge import DshBridgeManager, build_scrubbed_worker_env, resolve_node_binary
from .manifest import (
    DshAuditReport,
    DshBundleSpec,
    DshPluginEntry,
    audit_dsh_source,
    resolve_dsh_source,
)
from .plugin import app, manager
from .theme_import import ImportedTobiTheme, import_dsh_theme

__all__ = [
    "DshAuditReport",
    "DshBridgeManager",
    "DshBundleSpec",
    "DshPluginEntry",
    "ImportedTobiTheme",
    "app",
    "audit_dsh_source",
    "build_scrubbed_worker_env",
    "import_dsh_theme",
    "manager",
    "resolve_dsh_source",
    "resolve_node_binary",
]
