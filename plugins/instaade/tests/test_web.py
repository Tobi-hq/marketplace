"""WebView RPC observability: logs, monitoring, tail, telemetry."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("tobi_plugin_sdk")

from instaade import choose, runtime
from instaade.telemetry import telemetry
from test_plugin import KEY, PID, PLUGIN, LocalMachine
from tobi_plugin_sdk.runner import PluginHostWorker


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        telemetry.reset()

    def test_logs_and_filters(self):
        telemetry.log("one", source="plugin")
        warn = telemetry.log("two", level="warn", source="web", machine_id="m1")
        err = telemetry.log("secret three", level="error", source="api")
        logs = telemetry.logs()
        self.assertEqual([entry["seq"] for entry in logs], [1, 2, 3])
        self.assertEqual(logs[-1], err)
        self.assertEqual(len(telemetry.logs(since=warn["seq"])), 1)
        self.assertEqual(telemetry.logs(level="warn")[0]["message"], "two")
        self.assertEqual(telemetry.logs(source="plugin")[0]["message"], "one")
        self.assertEqual(telemetry.logs(machine_id="m1")[0]["seq"], warn["seq"])
        self.assertEqual(telemetry.logs(search="SECRET")[0]["seq"], 3)
        self.assertEqual(telemetry.logs(limit=1)[0]["seq"], 3)

    def test_transfer_progress_and_stats(self):
        tid = telemetry.transfer_begin(
            machine_id="m1",
            session_id="s1",
            op="write",
            path="a.bin",
            direction="up",
            total=100,
        )
        active = telemetry.snapshot()["active"]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["bytes_total"], 100)
        telemetry.transfer_progress(tid, 40)
        self.assertEqual(telemetry.snapshot()["active"][0]["bytes_done"], 40)
        telemetry.transfer_end(tid, ok=True, bytes_done=100)
        snap = telemetry.snapshot()
        self.assertEqual(snap["active"], [])
        self.assertEqual(snap["totals"]["files_written"], 1)
        self.assertEqual(snap["totals"]["bytes_written"], 100)
        self.assertEqual(snap["recent"][0]["state"], "done")

        tid = telemetry.transfer_begin(
            machine_id="m1",
            session_id="s1",
            op="read",
            path="b.bin",
            direction="down",
        )
        telemetry.transfer_end(tid, ok=False, error="boom")
        snap = telemetry.snapshot()
        self.assertEqual(snap["totals"]["errors"], 1)
        self.assertEqual(snap["totals"]["files_read"], 0)
        self.assertEqual(snap["recent"][0]["error"], "boom")
        self.assertEqual(telemetry.snapshot(machine_id="other")["active"], [])

    def test_samples_history(self):
        for i in range(3):
            telemetry.add_sample("m1", {"ts": i, "cpu_percent": i * 10})
        self.assertEqual([s["ts"] for s in telemetry.samples("m1")], [0, 1, 2])
        self.assertEqual(telemetry.latest_samples()["m1"]["ts"], 2)
        self.assertEqual(telemetry.samples("m1", limit=1)[0]["ts"], 2)
        self.assertEqual(telemetry.samples("missing"), [])


class WebRpcTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        runtime.reset_runtime()
        tmp = tempfile.TemporaryDirectory(prefix="insta web ")
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.api = LocalMachine()
        choose(KEY, "")
        for module in ("plugin", "sandbox"):
            self.enterContext(patch(f"instaade.{module}.Client", return_value=self.api))
        self.worker = PluginHostWorker()
        self.call = self.worker.dispatch
        self.loaded = await self.call(
            "host.load_plugin",
            {
                "plugin_id": PID,
                "plugin_dir": str(PLUGIN),
                "secrets": {"INSTABOX_API_KEY": KEY},
                "settings": {"remote_root": self.root},
                "permissions": {"sandbox_exec": True},
            },
        )
        self.addAsyncCleanup(self.call, "host.unload_plugin", {"plugin_id": PID})

    async def rpc(self, method, params=None):
        return await self.call(
            "rpc.invoke",
            {
                "plugin_id": PID,
                "method": f"ext.tobi-official.instaade.{method}",
                "params": params or {},
                "thread_id": "t",
            },
        )

    async def test_logs_incremental_and_filters(self):
        await self.rpc("select", {"machine_id": "m1"})
        await self.rpc("delete", {"machine_id": "m1", "confirm": "other"})
        await self.call(
            "command.invoke", {"plugin_id": PID, "command": "instabox", "args": "list"}
        )
        logs = await self.rpc("logs", {"since": 0})
        self.assertTrue(logs["ok"])
        self.assertGreaterEqual(len(logs["logs"]), 3)
        seq = logs["logs"][0]["seq"]
        self.assertTrue(all(entry["seq"] > seq for entry in logs["logs"][1:]))
        earlier = await self.rpc("logs", {"since": 0, "limit": 1})
        self.assertEqual(len(earlier["logs"]), 1)
        self.assertEqual(earlier["logs"][-1]["seq"], logs["logs"][-1]["seq"])
        after = await self.rpc("logs", {"since": seq})
        self.assertTrue(all(entry["seq"] > seq for entry in after["logs"]))
        errors = await self.rpc("logs", {"level": "error"})
        self.assertTrue(errors["logs"])
        self.assertTrue(all(entry["level"] == "error" for entry in errors["logs"]))
        commands = await self.rpc("logs", {"source": "command"})
        self.assertTrue(
            any("Demo · m1" in entry["message"] for entry in commands["logs"])
        )
        self.assertTrue((await self.rpc("logs", {"search": "操作已取消"}))["logs"])
        self.assertFalse((await self.rpc("logs", {"search": "no-such-text"}))["logs"])
        self.assertFalse((await self.rpc("logs", {"machine_id": "m-other"}))["logs"])

    async def test_status_monitor_sampling(self):
        res = await self.rpc("sample", {"machine_id": "m1"})
        self.assertTrue(res["ok"], res)
        sample = res["sample"]
        self.assertEqual(sample["machine_id"], "m1")
        self.assertEqual(sample["root"], self.root)
        self.assertIn("cpu_percent", sample)
        self.assertIn("top_processes", sample)
        self.assertIsInstance(res["history"], list)
        self.assertEqual(res["history"][-1]["machine_id"], "m1")
        overview = await self.rpc("overview")
        self.assertIn("m1", overview["samples"])
        self.assertEqual(overview["samples"]["m1"]["machine_id"], "m1")

        self.api.box["state"] = "stopped"
        stopped = await self.rpc("sample", {"machine_id": "m1"})
        self.assertFalse(stopped["ok"])
        self.assertIn("未运行", stopped["error"])
        self.assertFalse((await self.rpc("sample", {"machine_id": ""}))["ok"])

    async def test_remote_log_tail(self):
        logs_dir = Path(self.root, "logs")
        logs_dir.mkdir()
        (logs_dir / "app.log").write_text("line one\nline two\n")
        res = await self.rpc("tail", {"machine_id": "m1", "path": "logs/app.log"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["content"], "line one\nline two\n")
        self.assertEqual(res["path"], "logs/app.log")
        self.assertFalse(res["truncated"])

        missing = await self.rpc("tail", {"machine_id": "m1", "path": "logs/no.log"})
        self.assertFalse(missing["ok"])
        self.assertIn("不存在", missing["error"])
        escape = await self.rpc("tail", {"machine_id": "m1", "path": "../outside.log"})
        self.assertFalse(escape["ok"])
        absolute = await self.rpc("tail", {"machine_id": "m1", "path": "/etc/passwd"})
        self.assertFalse(absolute["ok"])
        protected = await self.rpc("tail", {"machine_id": "m1", "path": ".env"})
        self.assertFalse(protected["ok"])
        self.assertIn("受保护", protected["error"])
        (Path(self.root) / ".env").write_text("SECRET=1")
        link = logs_dir / "link.log"
        try:
            link.symlink_to(Path(self.root) / ".env")
        except OSError:
            pass
        else:
            linked = await self.rpc(
                "tail", {"machine_id": "m1", "path": "logs/link.log"}
            )
            self.assertFalse(linked["ok"])
            self.assertIn("受保护", linked["error"])
        self.assertFalse(
            (await self.rpc("tail", {"machine_id": "", "path": "a"}))["ok"]
        )

        big = Path(self.root, "logs", "big.log")
        big.write_text("A" * 50000)
        chunk = await self.rpc(
            "tail", {"machine_id": "m1", "path": "logs/big.log", "max_bytes": 4096}
        )
        self.assertTrue(chunk["ok"], chunk)
        self.assertTrue(chunk["truncated"])
        self.assertEqual(len(chunk["content"]), 4096)
        self.assertEqual(chunk["size"], 50000)

    async def test_overview_survives_api_error(self):
        with patch.object(self.api, "machines", side_effect=RuntimeError("rate limit")):
            res = await self.rpc("overview")
        self.assertTrue(res["ok"])
        self.assertEqual(res["machines"], [])
        self.assertIn("rate limit", res["error"])
        # Local observability still responds while the API is unavailable.
        logs = await self.rpc("logs")
        self.assertTrue(logs["ok"])
        self.assertTrue(logs["logs"])
