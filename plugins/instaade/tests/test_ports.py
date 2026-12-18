"""Native Tobi RPCs with real loopback sockets and an isolated CLI double."""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("tobi_plugin_sdk")

from instaade import runtime
from instaade.ports import HOST, Tunnels
from test_plugin import KEY, PID, PLUGIN, LocalMachine
from tobi_plugin_sdk import PortForwardRequest
from tobi_plugin_sdk.runner import PluginHostWorker

PROXY = """
import asyncio, os, sys
assert sys.argv[1:6] == ['port-forward', '--address', '127.0.0.1', '--', 'm1']
assert os.environ['INSTABOX_API_KEY'] == 'testing-key-not-a-credential'
assert os.environ['INSTABOX_API_URL'] == 'https://api.instabox.sh'
assert os.environ['INSTABOX_API_KEY'] not in str(sys.argv)
local, remote = map(int, sys.argv[6].split(':'))
async def forward(reader, writer):
    data = await reader.read(4096)
    if data:
        r, w = await asyncio.open_connection('127.0.0.1', remote)
        w.write(data)
        writer.write(await r.read(4096))
        await writer.drain()
        w.close()
    writer.close()
async def main():
    server = await asyncio.start_server(forward, '127.0.0.1', local)
    await server.serve_forever()
asyncio.run(main())
"""


async def echo(reader, writer):
    writer.write(await reader.read(4096))
    await writer.drain()
    writer.close()


@unittest.skipIf(os.name == "nt", "Test CLI uses a POSIX shebang")
class Ports(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        runtime.reset_runtime()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cli = Path(directory.name, "instabox")
        self.cli.write_text(f"#!{sys.executable}\n" + PROXY)
        self.cli.chmod(0o700)
        self.server = await asyncio.start_server(echo, HOST, 0)
        self.addAsyncCleanup(self.server.wait_closed)
        self.addCleanup(self.server.close)
        self.remote = self.server.sockets[0].getsockname()[1]
        self.tunnels = Tunnels("m1", KEY, str(self.cli))
        self.addAsyncCleanup(self.tunnels.clear, close=True)
        self.req = PortForwardRequest(remote_port=self.remote, protocol="tcp")

    async def assert_closed(self, port):
        with self.assertRaises(OSError):
            await asyncio.open_connection(HOST, port)

    async def test_native_rpc(self):
        self.enterContext(patch("instaade.sandbox.Client", return_value=LocalMachine()))
        call = PluginHostWorker().dispatch
        loaded = await call(
            "host.load_plugin",
            {
                "plugin_id": PID,
                "plugin_dir": str(PLUGIN),
                "settings": {
                    "instabox_cli": str(self.cli),
                    "remote_root": str(self.cli.parent),
                },
                "permissions": {"sandbox_exec": True, "spawn_subprocesses": True},
                "secrets": {"INSTABOX_API_KEY": KEY},
            },
        )
        self.addAsyncCleanup(call, "host.unload_plugin", {"plugin_id": PID})
        self.assertTrue(loaded["sandbox_backends"][0]["supports_port_forward"])
        session = await call(
            "sandbox.session.create",
            {
                "thread_id": "ports",
                "backend_id": "instabox",
                "policy": "danger-full-access",
                "config": {"machine_id": "m1"},
            },
        )
        self.assertTrue(session["supports_port_forward"])
        sid = {"session_id": session["session_id"]}
        for action in ("port.unforward", "session.suspend", "unload"):
            info = await call(
                "sandbox.port.forward",
                dict(**sid, remote_port=self.remote, label="app"),
            )
            port = info["local_port"]
            self.assertNotEqual(port, self.remote)
            self.assertEqual(info["local_url"], f"http://127.0.0.1:{port}")
            self.assertEqual((await call("sandbox.port.list", sid))["ports"], [info])
            reader, writer = await asyncio.open_connection(HOST, port)
            writer.write(b"hello\x00world")
            self.assertEqual(
                await asyncio.wait_for(reader.read(32), 3), b"hello\x00world"
            )
            writer.close()
            await writer.wait_closed()
            if action == "unload":
                await call("host.unload_plugin", {"plugin_id": PID})
            elif action == "session.suspend":
                await call("sandbox.session.suspend", sid)
                await call("sandbox.session.resume", sid)
            else:
                await call(
                    "sandbox.port.unforward", dict(**sid, forward_id=info["forward_id"])
                )
            await self.assert_closed(port)

    async def test_conflict_and_reuse(self):
        with self.assertRaisesRegex(RuntimeError, "占用"):
            await self.tunnels.forward(
                PortForwardRequest(remote_port=8080, local_port=self.remote)
            )
        a, b = await asyncio.gather(
            self.tunnels.forward(self.req), self.tunnels.forward(self.req)
        )
        self.assertEqual(a, b)
        self.assertIsNone(a.local_url)
        self.assertTrue(await self.tunnels.remove(a.forward_id))
        self.assertFalse(await self.tunnels.remove(a.forward_id))
        secure = await self.tunnels.forward(
            PortForwardRequest(
                remote_port=self.remote, local_port=a.local_port, protocol="https"
            )
        )
        self.assertEqual(secure.local_url, f"https://127.0.0.1:{a.local_port}")
        proc = self.tunnels._items[secure.forward_id][1]
        proc.kill()
        await proc.wait()
        self.assertEqual(await self.tunnels.listing(), [])

    async def test_validation(self):
        for opts in (
            {"remote_port": 65536},
            {"remote_port": 1, "local_port": 0},
            {"remote_port": 2, "public_preview": True},
        ):
            with self.assertRaises(ValueError):
                await self.tunnels.forward(PortForwardRequest(**opts))
        self.cli.unlink()
        with self.assertRaisesRegex(RuntimeError, "CLI"):
            await self.tunnels.forward(self.req)
        await self.tunnels.clear(close=True)
        with self.assertRaisesRegex(RuntimeError, "关闭"):
            await self.tunnels.forward(self.req)

    async def test_start_failure_and_timeout(self):
        self.cli.write_text("#!/bin/sh\nexit 3\n")
        with self.assertRaisesRegex(RuntimeError, "退出码 3"):
            await self.tunnels.forward(self.req)
        self.cli.write_text("#!/bin/sh\nexec sleep 30\n")
        with (
            patch("instaade.ports.START_TIMEOUT", 0.2),
            self.assertRaisesRegex(RuntimeError, "超时"),
        ):
            await self.tunnels.forward(self.req)
        self.assertEqual(await self.tunnels.listing(), [])

    async def test_panel_forward_rpc(self):
        fake = LocalMachine()
        for module in ("plugin", "sandbox"):
            self.enterContext(patch(f"instaade.{module}.Client", return_value=fake))
        call = PluginHostWorker().dispatch
        loaded = await call(
            "host.load_plugin",
            {
                "plugin_id": PID,
                "plugin_dir": str(PLUGIN),
                "settings": {
                    "instabox_cli": str(self.cli),
                    "remote_root": str(self.cli.parent),
                },
                "permissions": {"sandbox_exec": True, "spawn_subprocesses": True},
                "secrets": {"INSTABOX_API_KEY": KEY},
            },
        )
        self.addAsyncCleanup(call, "host.unload_plugin", {"plugin_id": PID})
        self.assertEqual(loaded["sandbox_backends"][0]["backend_id"], "instabox")

        async def rpc(method, params=None):
            return await call(
                "rpc.invoke",
                {
                    "plugin_id": PID,
                    "method": f"ext.tobi-official.instaade.{method}",
                    "params": params or {},
                    "thread_id": "t",
                },
            )

        self.assertFalse(
            (await rpc("forward", {"machine_id": "m1", "remote_port": "abc"}))["ok"]
        )
        self.assertFalse(
            (
                await rpc(
                    "forward",
                    {"machine_id": "m1", "remote_port": self.remote, "protocol": "ftp"},
                )
            )["ok"]
        )
        self.assertFalse(
            (
                await rpc(
                    "forward",
                    {"machine_id": "m1", "remote_port": self.remote, "local_port": 0},
                )
            )["ok"]
        )
        res = await rpc(
            "forward",
            {
                "machine_id": "m1",
                "remote_port": self.remote,
                "protocol": "tcp",
                "label": "app",
            },
        )
        self.assertTrue(res["ok"], res)
        forward = res["forward"]
        self.assertEqual(forward["machine_id"], "m1")
        self.assertEqual(forward["owner"], "panel")
        port = forward["local_port"]
        reader, writer = await asyncio.open_connection(HOST, port)
        writer.write(b"ping")
        self.assertEqual(await asyncio.wait_for(reader.read(16), 3), b"ping")
        writer.close()
        await writer.wait_closed()

        listing = await rpc("ports")
        self.assertEqual(
            [item["forward_id"] for item in listing["tunnels"]], [forward["forward_id"]]
        )
        overview = await rpc("overview")
        self.assertEqual(
            [item["forward_id"] for item in overview["tunnels"]],
            [forward["forward_id"]],
        )
        self.assertFalse((await rpc("unforward", {"forward_id": "missing"}))["ok"])
        self.assertTrue(
            (await rpc("unforward", {"forward_id": forward["forward_id"]}))["ok"]
        )
        with self.assertRaises(OSError):
            await asyncio.open_connection(HOST, port)
        self.assertEqual((await rpc("ports"))["tunnels"], [])

        # Suspending through the WebView RPC closes tunnels owned by the panel.
        again = await rpc(
            "forward",
            {"machine_id": "m1", "remote_port": self.remote, "protocol": "tcp"},
        )
        self.assertTrue(again["ok"], again)
        second_port = again["forward"]["local_port"]
        suspended = await rpc("action", {"machine_id": "m1", "action": "suspend"})
        self.assertTrue(suspended["ok"])
        self.assertEqual(fake.box["state"], "suspended")
        with self.assertRaises(OSError):
            await asyncio.open_connection(HOST, second_port)
        stopped = await rpc(
            "forward",
            {"machine_id": "m1", "remote_port": self.remote, "protocol": "tcp"},
        )
        self.assertFalse(stopped["ok"])
        self.assertIn("运行", stopped["error"])
