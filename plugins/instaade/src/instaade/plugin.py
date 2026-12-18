"""Tobi-native WebView console and human-only slash command."""

import shlex

from tobi_plugin_sdk import CommandContext, CommandResult, PluginApp

from . import VERSION, runtime
from .api import Client
from .ops import HELP, NO_KEY, manage
from .telemetry import telemetry
from .web import register_web_rpcs

app = PluginApp(plugin_id="tobi-official/instaade", name="InstaADE · InstaBox", version=VERSION)


@app.command("instabox", description="Manage InstaBox cloud sandboxes (/instabox) · 管理 InstaBox 云沙箱")
async def command(ctx: CommandContext, args: str):
    key = ctx.get_secret("INSTABOX_API_KEY")
    if not args or args == "help":
        return CommandResult(output=HELP)
    if not key:
        return CommandResult(ok=False, error=NO_KEY)
    try:
        output = await manage(Client(key), key, ctx.settings, shlex.split(args))
        telemetry.log(output, source="command")
        return CommandResult(output=output)
    except (RuntimeError, ValueError, OSError) as exc:
        message = str(exc).replace(key, "***")
        telemetry.log(message, level="error", source="command")
        return CommandResult(ok=False, error=message)


register_web_rpcs(app, lambda key: Client(key))


@app.on_shutdown
async def shutdown_plugin():
    await runtime.shutdown()
