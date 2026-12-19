"""Exercise the actual plugin worker, substituting only Instabox transport."""

import asyncio
import base64
import hashlib
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("tobi_plugin_sdk")

from instaade import choose, runtime
from instaade import pty as pty_module
from instaade.sandbox import InstaboxBackend, Session
from tobi_plugin_sdk import ExecRequest, SessionCreateRequest
from tobi_plugin_sdk.manifest import load_manifest_file
from tobi_plugin_sdk.runner import PluginHostWorker

PLUGIN = Path(__file__).resolve().parents[1]
KEY = "testing-key-not-a-credential"
PID = "tobi-official/instaade"


KEY_MATERIAL = b"instaade-test-host-key"
KEY_B64 = base64.b64encode(KEY_MATERIAL).decode()
FINGERPRINT = (
    base64.b64encode(hashlib.sha256(KEY_MATERIAL).digest()).rstrip(b"=").decode()
)
SSH_FAKE = "#!/bin/bash\nprintf 'BANNER-OK\\n'\nwhile IFS= read -r line; do\n  printf 'ECHO:%s\\n' \"$line\"\ndone\n"
KEYSCAN_FAKE = (
    f'#!/bin/bash\necho "# $5:$4 SSH-2.0-InstaBox_1.0"\n'
    f'echo "[$5]:$4 ssh-ed25519 {KEY_B64}"\n'
    f'echo "[$5]:$4 ssh-rsa NOT+VALID+BASE64!!"\n'
)


class LocalMachine:
    def __init__(self):
        self.box = {"id": "m1", "name": "Demo", "state": "running"}
        self.deleted = []
        self.revoked = []

    async def exec(self, mid, command, timeout=60, *, envs=None):
        assert mid == "m1"
        p = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            command,
            env={**os.environ, **(envs or {})},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(p.communicate(), timeout)
        return p.returncode, out.decode(), err.decode()

    async def machine(self, mid):
        assert mid == "m1"
        return self.box

    async def machines(self):
        return [] if self.deleted else [self.box]

    async def templates(self):
        return [{"id": "dev", "creatable": True}]

    async def sizes(self):
        return {"4:8192": (4, 8192), "8:16384": (8, 16384)}

    async def create(self, name, template="", *, size="default"):
        return self.box

    async def rename(self, mid, name):
        assert mid == "m1"
        self.box["name"] = name
        return self.box

    async def resize(self, mid, *, size=None, disk_gib=None):
        assert mid == "m1"
        if size:
            cpu, mem = (int(p) for p in size.split(":", 1))
            self.box["vcpus"] = cpu
            self.box["memMiB"] = mem
        if disk_gib is not None:
            self.box["persistentDiskGiB"] = disk_gib
        return self.box

    async def action(self, mid, op):
        self.box["state"] = {
            "suspend": "suspended",
            "resume": "running",
            "stop": "stopped",
            "start": "running",
        }[op]
        return self.box

    async def delete(self, mid):
        self.deleted.append(mid)

    async def ssh_token(self, mid, ttl_seconds=3600):
        assert mid == "m1"
        return {
            "id": "cn_local",
            "host": "gw.example",
            "port": 2200,
            "token": "ibssh_localtest",
            "hostKeyFingerprint": FINGERPRINT,
        }

    async def revoke_ssh_token(self, mid, token_id):
        assert mid == "m1"
        self.revoked.append((mid, token_id))


class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        runtime.reset_runtime()
        tmp = tempfile.TemporaryDirectory(prefix="cloud project ")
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
        self.create = {
            "thread_id": "t",
            "backend_id": "instabox",
            "policy": "danger-full-access",
            "workspace_root": "/local/project",
        }
        self.session = Session(self.api, "m1", "/local/project", self.root)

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

    async def cmd(self, args):
        return await self.call(
            "command.invoke", {"plugin_id": PID, "command": "instabox", "args": args}
        )

    async def test_web_manifest_and_assets(self):
        manifest = tomllib.loads((PLUGIN / "tobi-plugin.toml").read_text(encoding="utf-8"))
        self.assertEqual(manifest["plugin"]["version"], "0.5.0")
        self.assertEqual(manifest["plugin"]["icon"], "assets/instabox-logo.svg")
        parsed = load_manifest_file(PLUGIN / "tobi-plugin.toml")
        self.assertEqual(parsed.plugin_id, PID)
        self.assertEqual(len(parsed.capabilities.frontend.webview_slots), 1)
        self.assertEqual(parsed.capabilities.frontend.declarative_views, [])
        self.assertEqual(
            manifest["capabilities"]["backend"]["rpc_namespace"],
            "ext.tobi-official.instaade",
        )
        frontend = manifest["capabilities"]["frontend"]
        self.assertNotIn("declarative_views", frontend)
        slot = frontend["webview_slots"][0]
        self.assertEqual(
            (slot["id"], slot["slot"], slot["assets_dir"], slot["entry_html"]),
            ("instabox-fleet", "workbench.left_rail", "ui_dist", "index.html"),
        )
        self.assertTrue(slot.get("default_pinned"))
        dist = PLUGIN / "ui_dist"
        for name in (
            "index.html",
            "styles.css",
            "i18n.js",
            "bridge.js",
            "core.js",
            "views.js",
            "topology.js",
            "modals.js",
            "app.js",
        ):
            path = dist / name
            self.assertTrue(path.is_file(), name)
            self.assertGreater(path.stat().st_size, 500, name)
        html = (dist / "index.html").read_text(encoding="utf-8")
        for script_name in (
            "i18n.js",
            "bridge.js",
            "core.js",
            "views.js",
            "topology.js",
            "modals.js",
            "app.js",
        ):
            self.assertIn(f'<script src="{script_name}"></script>', html)
        self.assertNotIn("<script>", html)
        self.assertNotIn("onclick=", html)
        for marker in (
            'data-i18n="section_machines"',
            'data-i18n="section_monitor"',
            'data-i18n="section_ports"',
            'data-i18n="section_sync"',
            'data-i18n="section_topo"',
            'data-i18n="section_logs"',
        ):
            self.assertIn(marker, html)
        bridge = (dist / "bridge.js").read_text(encoding="utf-8")
        self.assertIn('RPC_PREFIX = "ext.tobi-official.instaade."', bridge)
        self.assertIn('type: "tobi:ready"', bridge)
        app_js = (dist / "app.js").read_text(encoding="utf-8")
        self.assertIn("tobi:rpc", bridge)
        self.assertIn("callRpc", app_js)
        for js_name in ("i18n.js", "bridge.js", "core.js", "views.js", "topology.js", "modals.js", "app.js"):
            js_src = (dist / js_name).read_text(encoding="utf-8")
            self.assertNotIn("eval(", js_src, js_name)
            self.assertNotIn("fetch(", js_src, js_name)

    async def test_worker_roundtrip(self):
        self.assertTrue(self.loaded["loaded"])
        self.assertEqual(self.loaded["sandbox_backends"][0]["backend_id"], "instabox")
        self.assertEqual(self.loaded["views"], [])
        full_methods = {item["full_method"] for item in self.loaded["rpcs"]}
        for name in (
            "overview",
            "logs",
            "tail",
            "sample",
            "options",
            "ports",
            "forward",
            "unforward",
            "select",
            "action",
            "create",
            "rename",
            "resize",
            "delete",
        ):
            self.assertIn(f"ext.tobi-official.instaade.{name}", full_methods)

        overview = await self.rpc("overview")
        self.assertTrue(overview["ok"])
        self.assertTrue(overview["has_key"])
        self.assertEqual(overview["version"], "0.5.0")
        self.assertEqual([m["id"] for m in overview["machines"]], ["m1"])
        self.assertEqual(overview["machines"][0]["name"], "Demo")
        self.assertEqual(overview["settings"]["remote_root"], self.root)
        self.assertNotIn(KEY, str(overview))
        self.assertIn(
            "新会话将使用 m1", str(await self.rpc("select", {"machine_id": "m1"}))
        )
        self.assertTrue((await self.cmd("list"))["ok"])
        self.assertIn("✓ m1", (await self.cmd("list"))["output"].replace("Demo · ", ""))

        info = await self.call("sandbox.session.create", self.create)
        self.assertEqual(info["state"], "ready")
        sid = {"session_id": info["session_id"]}
        sessions = (await self.rpc("overview"))["sessions"]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["machine_id"], "m1")
        self.assertEqual(sessions[0]["thread_id"], "t")
        file = {**sid, "path": "/local/project/a.txt"}
        await self.call("sandbox.fs.write", {**file, "content": "云端"})
        read = await self.call("sandbox.fs.read", file)
        self.assertEqual(read["content"], "云端")
        sync = (await self.rpc("overview"))["sync"]
        self.assertGreaterEqual(sync["totals"]["files_written"], 1)
        self.assertGreaterEqual(sync["totals"]["bytes_written"], len("云端".encode()))
        run = await self.call(
            "sandbox.exec.start",
            {
                **sid,
                "command": "printf '%s' \"$MSG\"; exit 7",
                "env": {"MSG": "$(false)"},
            },
        )
        self.assertEqual((run["stdout"], run["exit_code"]), ("$(false)", 7))
        for op, state in (("suspend", "suspended"), ("resume", "ready")):
            self.assertEqual(
                (await self.call("sandbox.session." + op, sid))["state"], state
            )
        await self.call("sandbox.session.destroy", sid)
        self.assertEqual((await self.rpc("overview"))["sessions"], [])
        self.assertFalse(self.api.deleted)
        self.assertTrue(Path(self.root, "a.txt").exists())

    async def test_web_rpc_lifecycle_and_options(self):
        opts = await self.rpc("options")
        self.assertTrue(opts["ok"])
        self.assertEqual([t["id"] for t in opts["templates"]], ["dev"])
        self.assertEqual([s["value"] for s in opts["sizes"]], ["4:8192", "8:16384"])
        self.assertEqual(opts["sizes"][1]["label"], "8 vCPU · 16 GiB")
        with patch.object(self.api, "create", return_value=self.api.box) as create:
            res = await self.rpc(
                "create", {"name": "demo", "template": "dev", "size": "8:16384"}
            )
            create.assert_awaited_once_with("demo", "dev", size="8:16384")
        self.assertTrue(res["ok"])
        self.assertIn("Demo", res["message"])
        self.assertFalse((await self.rpc("create", {"name": "  "}))["ok"])
        renamed = await self.rpc("rename", {"machine_id": "m1", "name": "Renamed"})
        self.assertTrue(renamed["ok"])
        self.assertEqual(self.api.box["name"], "Renamed")
        self.assertFalse(
            (await self.rpc("rename", {"machine_id": "m1", "name": ""}))["ok"]
        )
        with patch.object(self.api, "sizes", side_effect=RuntimeError("403")):
            opts = await self.rpc("options")
        self.assertEqual(opts["sizes"], [])
        self.assertIn("403", opts["sizes_error"])

    async def test_machine_actions_and_confirmations(self):
        self.assertFalse((await self.cmd("delete m1"))["ok"])
        self.assertFalse((await self.cmd("stop m1"))["ok"])
        res = await self.rpc("action", {"machine_id": "m1", "action": "stop"})
        self.assertFalse(res["ok"])
        self.assertIn("操作已取消", res["error"])
        res = await self.rpc(
            "action", {"machine_id": "m1", "action": "stop", "confirm": "other"}
        )
        self.assertFalse(res["ok"])
        self.assertEqual(self.api.box["state"], "running")
        res = await self.rpc(
            "action", {"machine_id": "m1", "action": "stop", "confirm": "m1"}
        )
        self.assertTrue(res["ok"])
        self.assertEqual(self.api.box["state"], "stopped")
        res = await self.rpc("action", {"machine_id": "m1", "action": "start"})
        self.assertTrue(res["ok"])
        self.assertEqual(self.api.box["state"], "running")
        res = await self.rpc("action", {"machine_id": "m1", "action": "suspend"})
        self.assertTrue(res["ok"])
        self.assertEqual(self.api.box["state"], "suspended")
        res = await self.rpc("action", {"machine_id": "m1", "action": "resume"})
        self.assertTrue(res["ok"])
        self.assertEqual(self.api.box["state"], "running")
        self.assertFalse(
            (await self.rpc("action", {"machine_id": "m1", "action": "bogus"}))["ok"]
        )
        self.assertTrue((await self.rpc("select", {"machine_id": "m1"}))["ok"])
        res = await self.rpc("delete", {"machine_id": "m1", "confirm": "other"})
        self.assertFalse(res["ok"])
        self.assertIn("操作已取消", res["error"])
        self.assertFalse(self.api.deleted)
        res = await self.rpc("delete", {"machine_id": "m1", "confirm": "m1"})
        self.assertTrue(res["ok"])
        self.assertEqual(self.api.deleted, ["m1"])
        overview = await self.rpc("overview")
        self.assertEqual(overview["selected"], "")
        logs = await self.rpc("logs", {"since": 0})
        self.assertTrue(any("已删除" in entry["message"] for entry in logs["logs"]))
        self.assertEqual(logs["logs"][-1]["source"], "web")

    async def test_missing_key_paths(self):
        worker = PluginHostWorker()
        call = worker.dispatch
        loaded = await call(
            "host.load_plugin",
            {
                "plugin_id": PID,
                "plugin_dir": str(PLUGIN),
                "secrets": {},
                "settings": {"remote_root": self.root},
                "permissions": {"sandbox_exec": True},
            },
        )
        self.addAsyncCleanup(call, "host.unload_plugin", {"plugin_id": PID})
        self.assertTrue(loaded["loaded"])
        overview = await call(
            "rpc.invoke",
            {
                "plugin_id": PID,
                "method": "ext.tobi-official.instaade.overview",
                "params": {},
                "thread_id": "t",
            },
        )
        self.assertFalse(overview["has_key"])
        self.assertIn("INSTABOX_API_KEY", overview["message"])
        res = await call(
            "rpc.invoke",
            {
                "plugin_id": PID,
                "method": "ext.tobi-official.instaade.select",
                "params": {"machine_id": "m1"},
                "thread_id": "t",
            },
        )
        self.assertFalse(res["ok"])
        self.assertIn("INSTABOX_API_KEY", res["error"])

    async def test_policy_and_binding(self):
        req = SessionCreateRequest(thread_id="t")
        backend = InstaboxBackend()
        with self.assertRaises(PermissionError):
            await backend.create_session(req)
        req.policy = "danger-full-access"
        with self.assertRaisesRegex(ValueError, "INSTABOX_API_KEY"):
            await backend.create_session(req)
        backend.secrets["INSTABOX_API_KEY"] = KEY
        with self.assertRaisesRegex(ValueError, "选用"):
            await backend.create_session(req)
        self.assertTrue((await self.cmd("use m1"))["ok"])
        req.config["remote_root"] = "/etc/../"
        with self.assertRaises(ValueError):
            await backend.create_session(req)
        req.config["remote_root"] = self.root
        self.api.box["state"] = "stopped"
        with (
            patch.object(self.api, "exec", return_value=(1, "", "")),
            self.assertRaisesRegex(RuntimeError, "尚未运行"),
        ):
            await backend.create_session(req)
        self.assertEqual(self.api.box["state"], "stopped")

    async def test_backend_targets_rpc(self):
        self.assertTrue((await self.cmd("use m1"))["ok"])
        res = await self.call("sandbox.backend.targets", {"backend_id": "instabox"})
        self.assertTrue(res["supports_targets"])
        self.assertEqual(len(res["targets"]), 1)
        target = res["targets"][0]
        self.assertEqual(target["target_id"], "m1")
        self.assertEqual(target["label"], "Demo")
        self.assertEqual(target["status"], "running")
        self.assertEqual(target["config"], {"machine_id": "m1"})
        self.assertTrue(target["is_default"])
        # The target's config feeds straight into session creation.
        info = await self.call(
            "sandbox.session.create",
            {
                **self.create,
                "config": {"machine_id": "m1", "remote_root": self.root},
            },
        )
        self.assertEqual(info["state"], "ready")
        await self.call("sandbox.session.destroy", {"session_id": info["session_id"]})

    async def test_create_session_fast_path(self):
        self.assertTrue((await self.cmd("use m1"))["ok"])
        backend = InstaboxBackend()
        backend.secrets["INSTABOX_API_KEY"] = KEY
        backend.settings["remote_root"] = self.root
        req = SessionCreateRequest(
            thread_id="t",
            policy="danger-full-access",
            config={"machine_id": "m1", "remote_root": self.root},
        )
        with (
            patch.object(self.api, "machine", wraps=self.api.machine) as machine,
            patch.object(self.api, "exec", wraps=self.api.exec) as execute,
        ):
            session = await backend.create_session(req)
        self.assertEqual(session.info({"state": "running"}).state, "ready")
        machine.assert_not_awaited()
        execute.assert_awaited_once()
        with patch.object(self.api, "exec", wraps=self.api.exec) as execute2:
            second = await backend.create_session(req)
        execute2.assert_not_awaited()
        await session.destroy()
        await second.destroy()

    async def test_create_session_error_disambiguation(self):
        self.assertTrue((await self.cmd("use m1"))["ok"])
        backend = InstaboxBackend()
        backend.secrets["INSTABOX_API_KEY"] = KEY
        backend.settings["remote_root"] = self.root
        req = SessionCreateRequest(
            thread_id="t",
            policy="danger-full-access",
            config={"machine_id": "m1", "remote_root": self.root},
        )
        with (
            patch.object(self.api, "exec", return_value=(1, "", "")),
            patch.object(self.api, "machine", wraps=self.api.machine) as machine,
            self.assertRaisesRegex(RuntimeError, "云端目录"),
        ):
            await backend.create_session(req)
        machine.assert_awaited_once()

    async def test_checkpoint_native_roundtrip(self):
        s = self.session
        s.thread_id = "thr_test"
        await s.git("init", "-q")
        await s.fs_write("f.txt", "one")
        ref = await s.checkpoint_create("turn_1")
        self.assertTrue(ref.checkpoint_id)
        self.assertEqual(ref.strategy, "git_tree")
        await s.fs_write("f.txt", "two")
        self.assertTrue(await s.checkpoint_restore(ref.checkpoint_id))
        self.assertEqual(await s.fs_read("f.txt"), "one")
        self.assertFalse(await s.checkpoint_restore("refs/tobi/checkpoints/x/missing"))
        self.assertFalse(await s.checkpoint_restore("evil; rm -rf /"))

    async def test_non_repo_cache_invalidated_by_git_init(self):
        s = self.session
        s.thread_id = "thr_test"
        self.assertEqual((await s.checkpoint_create("turn_a")).checkpoint_id, "")
        self.assertTrue((await s.git_status()).clean)
        # The agent initializes a repository through exec mid-session.
        await s.exec(ExecRequest(command="git init -q"))
        ref = await s.checkpoint_create("turn_b")
        self.assertTrue(ref.checkpoint_id)
        status = await s.git_status()
        self.assertIn("main", status.branch)

    async def test_checkpoint_non_repo_cached(self):
        s = self.session
        s.thread_id = "thr_test"
        first = await s.checkpoint_create("turn_a")
        self.assertEqual(first.checkpoint_id, "")
        with patch.object(self.api, "exec", wraps=self.api.exec) as execute:
            second = await s.checkpoint_create("turn_b")
            status = await s.git_status()
            diff = await s.git_diff()
        self.assertEqual(second.checkpoint_id, "")
        self.assertTrue(status.clean)
        self.assertEqual(diff.files, [])
        execute.assert_not_awaited()

    async def test_files(self):
        s = self.session
        path = "folder/中文 '$(false).bin"
        content = bytes(range(256)) * 240
        await s.fs_write(path, content)
        self.assertEqual(await s.fs_read(path, binary=True), content)
        self.assertEqual((await s.fs_stat(path)).size, len(content))
        self.assertEqual((await s.fs_list("folder"))[0].path, path)
        await s.fs_write(path, "")
        self.assertEqual(await s.fs_read(path), "")
        self.assertTrue(await s.fs_delete(path))
        self.assertFalse((await s.fs_stat(path)).exists)
        self.assertFalse(await s.fs_delete(path))
        Path(self.root, "escape").symlink_to(Path(self.root).parent)
        for forbidden in ("../x", "/etc/passwd", "escape/outside", "."):
            with self.assertRaises(PermissionError):
                await s.fs_write(forbidden, "blocked")

    async def test_file_sync_telemetry(self):
        s = self.session
        data = b"x" * 30000
        await s.fs_write("a.bin", data)
        self.assertEqual(await s.fs_read("a.bin", binary=True), data)
        await s.fs_delete("a.bin")
        snap = (await self.rpc("overview"))["sync"]
        self.assertEqual(snap["active"], [])
        self.assertEqual(snap["totals"]["files_written"], 1)
        self.assertEqual(snap["totals"]["bytes_written"], len(data))
        self.assertEqual(snap["totals"]["files_read"], 1)
        self.assertEqual(snap["totals"]["bytes_read"], len(data))
        self.assertEqual(snap["totals"]["files_deleted"], 1)
        self.assertEqual([r["op"] for r in snap["recent"]], ["delete", "read", "write"])
        self.assertEqual(snap["recent"][1]["path"], "a.bin")
        self.assertEqual(snap["recent"][1]["direction"], "down")
        self.assertEqual(snap["recent"][0]["state"], "done")

    async def test_sync_guard_before_transport(self):
        s = self.session
        with patch.object(self.api, "exec") as execute:
            for path in (
                ".git/config",
                "sub/.env.local",
                ".ssh/config",
                "server.pem",
                "/local/project/.env",
            ):
                with self.assertRaises(PermissionError):
                    await s.fs_write(path, b"dummy")
                with self.assertRaises(PermissionError):
                    await s.fs_delete(path)
                with self.assertRaises(PermissionError):
                    await s.fs_read(path, binary=True)
            execute.assert_not_called()
        await s.fs_write(".env.example", "placeholder")
        self.assertEqual(await s.fs_read(".env.example"), "placeholder")

    async def test_sync_scan_and_chunks(self):
        directory = Path(self.root, "sub")
        directory.mkdir()
        for name in (".tobi-" + "a" * 32, ".env", ".git", "key.pem"):
            (directory / name).touch()
        if hasattr(os, "mkfifo"):
            os.mkfifo(directory / "pipe")
        data = bytes(range(256)) * 1600
        (directory / "source.bin").write_bytes(data)
        self.assertEqual(
            [e.path for e in await self.session.fs_list("sub")], ["sub/source.bin"]
        )
        with patch.object(self.api, "exec", wraps=self.api.exec) as execute:
            self.assertEqual(
                await self.session.fs_read("sub/source.bin", binary=True), data
            )
            self.assertEqual(execute.await_count, 2)
        with (
            patch.object(self.session, "_file", return_value=([1, 10, 1], "YQ==")),
            self.assertRaisesRegex(OSError, "分块不完整"),
        ):
            await self.session.fs_read("sub/source.bin", binary=True)

    async def test_remote_search(self):
        s = self.session
        await s.fs_write("src/one.py", "hello\nneedle.\nneedle2")
        await s.fs_write("two.py", "needle3")
        self.assertEqual(await s.fs_glob("**/*.py"), ["src/one.py", "two.py"])
        matches = await s.fs_grep("needle.", regex=False)
        self.assertEqual([(m.path, m.line) for m in matches], [("src/one.py", 2)])
        matches = await s.fs_grep(r"needle\d", max_matches=1)
        self.assertEqual([m.text for m in matches], ["needle2"])

    async def test_git(self):
        s = self.session
        await s.git("init", "-q")
        await s.fs_write("hello world", "first")
        self.assertIn("hello world", (await s.git_status()).untracked)
        await s.git("add", "hello world")
        await s.fs_write("hello world", "second")
        status = await s.git_status()
        self.assertEqual(status.modified, status.staged)
        self.assertEqual((await s.git_diff(staged=True)).files, ["hello world"])
        self.assertIn("+second", (await s.git_diff(path="hello world")).diff)
        with self.assertRaises(ValueError):
            await s.git_diff(base="--output=bad")

    async def test_git_without_repository(self):
        # turn.start takes its checkpoint through git_status without a
        # try/except, so a plain non-Git workspace must degrade, not raise.
        s = self.session
        await s.fs_write("notes.txt", "普通文件")
        status = await s.git_status()
        self.assertEqual(status.branch, "")
        self.assertTrue(status.clean)
        self.assertEqual(
            (status.staged, status.modified, status.untracked), ([], [], [])
        )
        self.assertEqual((await s.git_diff()).diff, "")
        self.assertEqual((await s.git_diff(staged=True)).files, [])
        self.assertEqual((await s.git_diff(path="notes.txt")).files, [])

    async def test_git_rpc_without_repository(self):
        # Exact worker path used by turn.start checkpoints and the Changes pane.
        self.assertTrue((await self.cmd("use m1"))["ok"])
        info = await self.call("sandbox.session.create", self.create)
        sid = {"session_id": info["session_id"]}
        status = await self.call("sandbox.git.status", sid)
        self.assertEqual(status["branch"], "")
        self.assertTrue(status["clean"])
        self.assertEqual((status["staged"], status["untracked"]), ([], []))
        diff = await self.call("sandbox.git.diff", sid)
        self.assertEqual((diff["diff"], diff["files"]), ("", []))
        await self.call("sandbox.session.destroy", sid)

    async def test_pty_worker_rpc(self):
        tmp = tempfile.TemporaryDirectory(prefix="instaade pty bins ")
        self.addCleanup(tmp.cleanup)
        bins = Path(tmp.name)
        ssh = bins / "ssh"
        ssh.write_text(SSH_FAKE)
        ssh.chmod(0o755)
        keyscan = bins / "keyscan"
        keyscan.write_text(KEYSCAN_FAKE)
        keyscan.chmod(0o755)
        self.addCleanup(pty_module.cleanup_hosts_cache)
        with (
            patch.object(pty_module, "SSH_BIN", str(ssh)),
            patch.object(pty_module, "KEYSCAN_BIN", str(keyscan)),
        ):
            self.assertTrue((await self.cmd("use m1"))["ok"])
            info = await self.call("sandbox.session.create", self.create)
            self.assertTrue(info["supports_pty"])
            sid = {"session_id": info["session_id"]}
            pty = await self.call("sandbox.pty.open", {**sid, "cols": 90, "rows": 30})
            self.assertEqual((pty["cols"], pty["rows"]), (90, 30))
            self.assertTrue(pty["pty_id"])
            await self.call(
                "sandbox.pty.write", {**sid, "pty_id": pty["pty_id"], "data": "hi\n"}
            )
            await self.call(
                "sandbox.pty.resize",
                {**sid, "pty_id": pty["pty_id"], "cols": 120, "rows": 40},
            )
            closed = await self.call(
                "sandbox.pty.close", {**sid, "pty_id": pty["pty_id"]}
            )
            self.assertTrue(closed["ok"])
            self.assertEqual(self.api.revoked, [("m1", "cn_local")])
            await self.call("sandbox.session.destroy", sid)

    async def test_git_genuine_errors_still_raise(self):
        s = self.session
        await s.git("init", "-q")
        with self.assertRaisesRegex(RuntimeError, "fatal"):
            await s.git_diff(base="nosuchref")

    async def test_timeout_and_cancel(self):
        s = self.session
        result = await s.exec(ExecRequest(argv=["sleep", "5"], timeout_s=0.15))
        self.assertTrue(result.timed_out)
        task = asyncio.create_task(
            s.exec(ExecRequest(exec_id="job", command="sleep 5"))
        )
        await asyncio.sleep(0.15)
        self.assertTrue(await s.cancel("job"))
        self.assertEqual((await task).exit_code, 130)
        self.assertFalse(await s.cancel("job"))
