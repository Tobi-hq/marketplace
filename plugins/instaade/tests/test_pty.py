"""Interactive terminals: fake ssh/keyscan binaries, stub host, real PTYs."""

import asyncio
import base64
import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("tobi_plugin_sdk")

from instaade import pty as pty_module
from instaade.sandbox import Session
from tobi_plugin_sdk import PtyOpenRequest

KEY_MATERIAL = b"instaade-test-host-key"
KEY_B64 = base64.b64encode(KEY_MATERIAL).decode()
FINGERPRINT = (
    base64.b64encode(hashlib.sha256(KEY_MATERIAL).digest()).rstrip(b"=").decode()
)

SSH_FAKE = """#!/bin/bash
printf 'BANNER-OK\\n'
while IFS= read -r line; do
  printf 'ECHO:%s\\n' "$line"
done
"""

KEYSCAN_FAKE = f"""#!/bin/bash
echo "# $5:$4 SSH-2.0-InstaBox_1.0"
echo "[$5]:$4 ssh-ed25519 {KEY_B64}"
echo "[$5]:$4 ssh-rsa NOT+VALID+BASE64!!"
"""


def _bin(directory: Path, name: str, content: str) -> str:
    path = directory / name
    path.write_text(content)
    path.chmod(0o755)
    return str(path)


async def _wait_until(predicate, timeout=6.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timeout waiting for {predicate}")
        await asyncio.sleep(0.05)


class StubHost:
    def __init__(self):
        self.outputs: list[tuple[str, str]] = []
        self.exits: list[tuple[str, int]] = []

    async def notify_sandbox_pty_output(self, pty_id, data, *, session_id=None):
        self.outputs.append((pty_id, data))

    async def notify_sandbox_pty_exit(self, pty_id, exit_code, *, session_id=None):
        self.exits.append((pty_id, exit_code))


class FakeApi:
    def __init__(self):
        self.revoked: list[tuple[str, str]] = []
        self.state = "running"
        self.fingerprint = FINGERPRINT

    async def machine(self, mid):
        return {"id": mid, "name": "Demo", "state": self.state}

    async def ssh_token(self, mid, ttl_seconds=3600):
        return {
            "id": "cn_test",
            "host": "gw.example",
            "port": 2200,
            "token": "ibssh_testtoken",
            "hostKeyFingerprint": self.fingerprint,
        }

    async def revoke_ssh_token(self, mid, token_id):
        self.revoked.append((mid, token_id))


class PtyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="instaade pty ")
        self.addCleanup(tmp.cleanup)
        self.bin_dir = Path(tmp.name)
        self.ssh = _bin(self.bin_dir, "ssh", SSH_FAKE)
        self.keyscan = _bin(self.bin_dir, "keyscan", KEYSCAN_FAKE)
        for name, value in (("SSH_BIN", self.ssh), ("KEYSCAN_BIN", self.keyscan)):
            self.enterContext(patch.object(pty_module, name, value))
        self.addCleanup(pty_module.cleanup_hosts_cache)
        self.api = FakeApi()
        self.session = Session(self.api, "m1", "/local/project", "/remote/root")
        self.session.host = StubHost()

    async def test_pty_roundtrip(self):
        info = await self.session.pty_open(
            PtyOpenRequest(cols=90, rows=30, cwd="/remote/root", shell="bash")
        )
        self.assertEqual(
            (info.cols, info.rows, info.shell, info.cwd),
            (90, 30, "bash", "/remote/root"),
        )
        host = self.session.host
        await _wait_until(lambda: any("BANNER-OK" in data for _, data in host.outputs))
        await self.session.pty_write(info.pty_id, "hi\n")
        await _wait_until(lambda: any("ECHO:hi" in data for _, data in host.outputs))
        await self.session.pty_resize(info.pty_id, 120, 40)
        self.assertTrue(await self.session.pty_close(info.pty_id))
        await _wait_until(lambda: host.exits and host.exits[0][0] == info.pty_id)
        self.assertEqual(self.api.revoked, [("m1", "cn_test")])
        self.assertFalse(await self.session.pty_close(info.pty_id))

    async def test_pty_validation(self):
        for req in (
            PtyOpenRequest(shell="bad shell; rm"),
            PtyOpenRequest(env={"BAD-NAME": "x"}),
            PtyOpenRequest(cwd="/ok\0bad"),
        ):
            with self.assertRaises(ValueError):
                await self.session.pty_open(req)
        self.assertFalse(self.session.ptys._items)

    async def test_pty_cwd_translation(self):
        # The harness passes the workspace_handle URI, not a remote path.
        info = await self.session.pty_open(
            PtyOpenRequest(cwd=f"instabox://{self.session.machine_id}/remote/root")
        )
        self.assertEqual(info.cwd, "/remote/root")
        await self.session.pty_close(info.pty_id)
        # Relative paths and the local workspace root fall back to the
        # session's remote root instead of failing the terminal open.
        for fallback in (".", "", "/local/project"):
            info = await self.session.pty_open(PtyOpenRequest(cwd=fallback))
            self.assertEqual(info.cwd, "/remote/root")
            await self.session.pty_close(info.pty_id)

    async def test_pty_requires_running_machine(self):
        self.api.state = "suspended"
        with self.assertRaisesRegex(RuntimeError, "尚未运行"):
            await self.session.pty_open(PtyOpenRequest())

    async def test_pty_fingerprint_mismatch(self):
        self.api.fingerprint = base64.b64encode(
            hashlib.sha256(b"other").digest()
        ).decode()
        with self.assertRaisesRegex(RuntimeError, "指纹不匹配"):
            await self.session.pty_open(PtyOpenRequest())
        self.assertFalse(self.session.ptys._items)
        self.assertEqual(self.api.revoked, [])

    async def test_pty_lifecycle_cleanup(self):
        first = await self.session.pty_open(PtyOpenRequest())
        second = await self.session.pty_open(PtyOpenRequest())
        await self.session.destroy()
        host = self.session.host
        await _wait_until(
            lambda: (
                {pty_id for pty_id, _ in host.exits} == {first.pty_id, second.pty_id}
            )
        )
        self.assertEqual(len(self.api.revoked), 2)
        self.assertFalse(self.session.ptys._items)

    async def test_pty_write_after_close(self):
        info = await self.session.pty_open(PtyOpenRequest())
        await self.session.pty_close(info.pty_id)
        with self.assertRaisesRegex(RuntimeError, "已关闭"):
            await self.session.pty_write(info.pty_id, "x")
