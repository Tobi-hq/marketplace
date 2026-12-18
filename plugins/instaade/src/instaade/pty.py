"""Interactive terminals on Instabox machines via API-issued SSH tokens.

Each terminal issues a short-lived machine SSH token through the v1 API,
verifies the gateway host key against the API-provided fingerprint (pinned,
stronger than trust-on-first-use), and runs the system ``ssh`` client under a
local PTY. Output reaches Tobi through ``HostClient`` notifications in order;
closing revokes the token it created.
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import contextlib
import hashlib
import os
import re
import shlex
import shutil
import signal
import struct
import tempfile
import threading
import uuid
from pathlib import Path

from tobi_plugin_sdk import PtyInfo, PtyOpenRequest

from .telemetry import telemetry

try:  # POSIX only; Windows refuses pty_open with a clear error instead.
    import fcntl
    import pty as pty_mod
    import termios
except ImportError:  # pragma: no cover - Windows
    fcntl = pty_mod = termios = None

# Overridable in tests; empty means resolve from PATH.
SSH_BIN = ""
KEYSCAN_BIN = ""

_SHELL_RE = re.compile(r"^[A-Za-z0-9_./-]{1,64}$")
_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_TOKEN_TTL = 3600
_CHUNK = 65536

_hosts_dir: tempfile.TemporaryDirectory | None = None
_hosts_lock = threading.RLock()
_hosts_entries: dict[tuple[str, int], str] = {}
_registry: dict[int, Ptys] = {}
_registry_lock = threading.Lock()


def _bin(configured: str, name: str, windows: str) -> str:
    if configured:
        return configured
    found = shutil.which(name)
    if os.name == "nt" and not found:
        found = shutil.which(windows)
    if not found:
        raise RuntimeError(f"未找到 {name}，请安装 OpenSSH 客户端。")
    return found


def _fingerprint(key_b64: str) -> str:
    digest = hashlib.sha256(base64.b64decode(key_b64, validate=True)).digest()
    return base64.b64encode(digest).rstrip(b"=").decode()


def _norm_fp(value: str) -> str:
    return value.strip().removeprefix("SHA256:").rstrip("=")


def _hosts_file() -> Path:
    global _hosts_dir
    with _hosts_lock:
        if _hosts_dir is None:
            _hosts_dir = tempfile.TemporaryDirectory(prefix="instaade-hosts-")
        return Path(_hosts_dir.name) / "known_hosts"


async def _verified_key_line(host: str, port: int, fingerprint: str) -> str:
    """Pin the gateway: keyscan must match the API-provided fingerprint."""
    keyscan = _bin(KEYSCAN_BIN, "ssh-keyscan", "ssh-keyscan.exe")
    proc = await asyncio.create_subprocess_exec(
        keyscan,
        "-T",
        "5",
        "-p",
        str(port),
        host,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=os.name != "nt",
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 15)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        raise RuntimeError("获取 Instabox SSH 网关主机密钥超时。") from None
    expected = _norm_fp(fingerprint)
    for line in out.decode("utf-8", errors="replace").splitlines():
        # ssh-keyscan interleaves "# host:port SSH-2.0-..." banner comments
        # with the key lines; skip them and any malformed line.
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            got = _fingerprint(parts[2])
        except ValueError:
            continue
        if got == expected:
            return line
    raise RuntimeError(
        "Instabox SSH 网关主机密钥指纹不匹配，已拒绝连接。请刷新机器状态后重试。"
    )


async def _pinned_known_hosts(host: str, port: int, fingerprint: str) -> Path:
    key = (host, port)
    with _hosts_lock:
        if key not in _hosts_entries:
            _hosts_entries[key] = await _verified_key_line(host, port, fingerprint)
            path = _hosts_file()
            path.write_text("\n".join(_hosts_entries.values()) + "\n")
        return _hosts_file()


async def _stop(proc) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        if os.name == "nt":
            proc.terminate()
        else:
            os.killpg(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), 2)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            if os.name == "nt":
                proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()


class _Handle:
    def __init__(self, manager, pty_id, proc, master, token_id, shell, cwd):
        self.manager = manager
        self.pty_id = pty_id
        self.proc = proc
        self.master = master
        self.machine_id = manager.machine_id
        self.token_id = token_id
        self.shell = shell
        self.cwd = cwd
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.queue: asyncio.Queue[tuple[str, str | None]] = asyncio.Queue()
        self.pump = asyncio.create_task(manager._drain(self))
        self.stopping = False


class Ptys:
    """Per-session interactive terminals; closing revokes each token."""

    def __init__(self, session):
        self.session = session
        self.machine_id = session.machine_id
        self._items: dict[str, _Handle] = {}
        self._lock = asyncio.Lock()
        self.closed = False

    def _register(self) -> None:
        with _registry_lock:
            _registry[id(self)] = self

    def _unregister(self) -> None:
        with _registry_lock:
            _registry.pop(id(self), None)

    async def open(self, req: PtyOpenRequest) -> PtyInfo:
        if os.name == "nt" or fcntl is None:
            raise RuntimeError("Windows 暂不支持交互终端。")
        cols = req.cols if type(req.cols) is int and 1 <= req.cols <= 1000 else 80
        rows = req.rows if type(req.rows) is int and 1 <= req.rows <= 1000 else 24
        # The harness routes proxied terminals here with the session's
        # workspace_handle URI (instabox://<machine><root>), not a remote
        # path; translate it instead of rejecting it. Relative paths and the
        # local workspace root fall back to the session's remote root.
        cwd = req.cwd or ""
        handle_prefix = f"instabox://{self.machine_id}"
        if cwd.startswith(handle_prefix):
            cwd = cwd[len(handle_prefix) :] or self.session.root
        elif not cwd.startswith("/"):
            cwd = self.session.root
        if cwd == self.session.workspace:
            cwd = self.session.root
        if "\0" in cwd or len(cwd) > 4096:
            raise ValueError("无效的终端目录。")
        shell = req.shell or "bash"
        if not _SHELL_RE.fullmatch(shell):
            raise ValueError("无效的终端 shell 名称。")
        for name, value in (req.env or {}).items():
            if not _ENV_RE.fullmatch(str(name)) or not isinstance(value, str):
                raise ValueError("无效的终端环境变量。")
        async with self._lock:
            if self.closed:
                raise RuntimeError("会话已关闭")
            machine = await self.session.api.machine(self.machine_id)
            if machine.get("state") != "running":
                raise RuntimeError("机器尚未运行，请先启动或恢复机器再打开终端。")
            token = await self.session.api.ssh_token(self.machine_id, _TOKEN_TTL)
            hosts = await _pinned_known_hosts(
                token["host"], token["port"], token["hostKeyFingerprint"]
            )
            remote = " && ".join(
                [f"export {k}={shlex.quote(v)}" for k, v in (req.env or {}).items()]
                + [f"cd {shlex.quote(cwd)}", f"exec {shell} -l"]
            )
            master, slave = pty_mod.openpty()
            argv = [
                _bin(SSH_BIN, "ssh", "ssh.exe"),
                "-tt",
                "-F",
                "/dev/null",
                "-p",
                str(token["port"]),
                "-o",
                f"UserKnownHostsFile={hosts}",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=15",
                "-o",
                "ServerAliveInterval=30",
                "-o",
                "ServerAliveCountMax=4",
                "-o",
                "LogLevel=ERROR",
                f"{token['token']}@{token['host']}",
                remote,
            ]
            env = {
                k: os.environ[k]
                for k in ("HOME", "PATH", "SYSTEMROOT", "USERPROFILE", "TEMP", "TMP")
                if k in os.environ
            }
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    env=env,
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                    start_new_session=os.name != "nt",
                )
            finally:
                os.close(slave)
            handle = _Handle(
                self,
                uuid.uuid4().hex,
                proc,
                master,
                token["id"],
                shell,
                cwd,
            )
            self._resize(handle, cols, rows)
            os.set_blocking(master, False)
            asyncio.get_running_loop().add_reader(master, self._readable, handle)
            self._items[handle.pty_id] = handle
            self._register()
            telemetry.log(
                f"终端已打开 {self.machine_id} · {token['host']}:{token['port']}",
                source="pty",
                machine_id=self.machine_id,
            )
            return PtyInfo(
                pty_id=handle.pty_id, shell=shell, cwd=cwd, cols=cols, rows=rows
            )

    def _resize(self, handle: _Handle, cols: int, rows: int) -> None:
        if fcntl is None:
            return
        with contextlib.suppress(OSError):
            fcntl.ioctl(
                handle.master,
                termios.TIOCSWINSZ,
                struct.pack("HHHH", rows, cols, 0, 0),
            )

    def _readable(self, handle: _Handle) -> None:
        try:
            data = os.read(handle.master, _CHUNK)
        except OSError:
            data = b""
        if data:
            text = handle.decoder.decode(data)
            if text:
                handle.queue.put_nowait(("out", text))
            return
        asyncio.get_running_loop().remove_reader(handle.master)
        handle.queue.put_nowait(("exit", None))

    async def _drain(self, handle: _Handle) -> None:
        host = self.session.host
        while True:
            kind, payload = await handle.queue.get()
            if kind == "out":
                if host is not None:
                    with contextlib.suppress(Exception):
                        await host.notify_sandbox_pty_output(
                            handle.pty_id, payload, session_id=self.session.session_id
                        )
                continue
            code = handle.proc.returncode
            if code is None:
                with contextlib.suppress(Exception):
                    code = await asyncio.wait_for(handle.proc.wait(), 3)
            if host is not None:
                with contextlib.suppress(Exception):
                    await host.notify_sandbox_pty_exit(
                        handle.pty_id,
                        int(code or 0),
                        session_id=self.session.session_id,
                    )
            if handle.stopping:
                return
            await self._reap(handle)
            return

    async def _reap(self, handle: _Handle) -> None:
        self._items.pop(handle.pty_id, None)
        if not self._items:
            self._unregister()
        with contextlib.suppress(OSError):
            os.close(handle.master)
        with contextlib.suppress(Exception):
            await self.session.api.revoke_ssh_token(handle.machine_id, handle.token_id)
        telemetry.log(
            f"终端已关闭 {handle.machine_id}",
            source="pty",
            machine_id=handle.machine_id,
        )

    async def write(self, pty_id: str, data: str) -> None:
        handle = self._items.get(pty_id)
        if handle is None:
            raise RuntimeError("终端不存在或已关闭。")
        with contextlib.suppress(OSError):
            os.write(handle.master, data.encode("utf-8", errors="replace"))

    def resize(self, pty_id: str, cols: int, rows: int) -> None:
        handle = self._items.get(pty_id)
        if handle is None:
            raise RuntimeError("终端不存在或已关闭。")
        if (
            type(cols) is int
            and type(rows) is int
            and 0 < cols <= 1000
            and 0 < rows <= 1000
        ):
            self._resize(handle, cols, rows)

    async def close(self, pty_id: str) -> bool:
        handle = self._items.pop(pty_id, None)
        if handle is None:
            return False
        await self._shutdown(handle)
        return True

    async def _shutdown(self, handle: _Handle) -> None:
        handle.stopping = True
        with contextlib.suppress(Exception):
            asyncio.get_running_loop().remove_reader(handle.master)
        handle.queue.put_nowait(("exit", None))
        await _stop(handle.proc)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(handle.pump, 3)
        await self._reap(handle)

    async def clear(self) -> None:
        self.closed = True
        for handle in list(self._items.values()):
            self._items.pop(handle.pty_id, None)
            await self._shutdown(handle)
        self._unregister()


async def close_all_ptys() -> int:
    with _registry_lock:
        managers = list(_registry.values())
    for manager in managers:
        with contextlib.suppress(Exception):
            await manager.clear()
    return len(managers)


def cleanup_hosts_cache() -> None:
    global _hosts_dir
    with _hosts_lock:
        _hosts_entries.clear()
        if _hosts_dir is not None:
            _hosts_dir.cleanup()
            _hosts_dir = None
