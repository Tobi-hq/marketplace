"""Private loopback tunnels owned by a single sandbox session."""

import asyncio
import contextlib
import os
import platform
import shutil
import signal
import socket
import sys
import threading
import time
import uuid
from pathlib import Path

from tobi_plugin_sdk import PortForwardInfo, PortForwardRequest

from .api import segment
from .telemetry import telemetry

HOST = "127.0.0.1"
START_TIMEOUT = 12


def executable(configured: str) -> Path:
    # Prefer the native CLI over npm's node wrapper so shutdown owns the listener.
    name = "instabox.exe" if os.name == "nt" else "instabox"
    if configured:
        candidates = [Path(configured).expanduser()]
    else:
        search = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
        found = shutil.which(name, path=search) if search else None
        candidates = [Path(found)] if found else []
        candidates += [
            Path.home() / ".local/bin" / name,
            Path("/opt/homebrew/bin") / name,
            Path("/usr/local/bin") / name,
        ]
    for candidate in candidates:
        if not candidate.is_absolute():
            continue
        path = candidate.resolve()
        if path.name == "instabox.mjs":
            arch = (
                "arm64"
                if platform.machine().lower() in {"aarch64", "arm64"}
                else "amd64"
            )
            system = "windows" if os.name == "nt" else sys.platform
            path = (
                path.parents[1]
                / "cli"
                / f"instabox-{system}-{arch}{'.exe' if os.name == 'nt' else ''}"
            )
        if (
            path.is_file()
            and os.access(path, os.X_OK)
            and (os.name != "nt" or path.suffix.lower() == ".exe")
        ):
            return path
    raise RuntimeError(
        "未找到 Instabox CLI，请安装官方 CLI 或在插件设置填写 instabox_cli 绝对路径。"
    )


def local_port(req: PortForwardRequest) -> int:
    def available(number):
        with socket.socket() as probe:
            probe.bind((HOST, number))
            return probe.getsockname()[1]

    try:
        return available(req.local_port or req.remote_port)
    except OSError as exc:
        if req.local_port is not None:
            raise RuntimeError(
                f"本地端口 {req.local_port} 被占用或不可用，请换端口或留空。"
            ) from exc
        return available(0)


async def stop(proc):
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


async def ready(proc, port):
    async with asyncio.timeout(START_TIMEOUT):
        while proc.returncode is None:
            try:
                _, writer = await asyncio.open_connection(HOST, port)
            except OSError:
                await asyncio.sleep(0.08)
                continue
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            if proc.returncode is None:
                return
    raise RuntimeError(
        f"Instabox 隧道启动失败（退出码 {proc.returncode}），请检查 CLI、机器状态和 SSH 权限。"
    )


_registry: dict[int, "Tunnels"] = {}
_registry_lock = threading.Lock()


def _register(tunnels: "Tunnels") -> None:
    with _registry_lock:
        _registry[id(tunnels)] = tunnels


def _unregister(tunnels: "Tunnels") -> None:
    with _registry_lock:
        _registry.pop(id(tunnels), None)


def _registered() -> list["Tunnels"]:
    with _registry_lock:
        return list(_registry.values())


class Tunnels:
    def __init__(
        self,
        machine_id: str,
        api_key: str,
        cli: str,
        *,
        owner: str = "session",
    ):
        self.machine_id = segment(machine_id)
        self._key = api_key.strip()
        self.cli = cli
        self.owner = owner
        self.created_at = time.time()
        self._lock = asyncio.Lock()
        self._items: dict[str, tuple[PortForwardInfo, asyncio.subprocess.Process]] = {}
        self.closed = False

    async def forward(self, req: PortForwardRequest) -> PortForwardInfo:
        if req.public_preview:
            raise ValueError("仅支持本地私有隧道，不提供公网预览。")
        if any(
            not 1 <= n <= 65535
            for n in (req.remote_port, req.local_port)
            if n is not None
        ):
            raise ValueError("端口范围为 1–65535")
        async with self._lock:
            if self.closed:
                raise RuntimeError("会话已关闭")
            if not self._key:
                raise RuntimeError("请配置 INSTABOX_API_KEY")
            for info, proc in self._items.values():
                if (
                    proc.returncode is None
                    and info.remote_port == req.remote_port
                    and info.protocol == req.protocol
                    and req.local_port in (None, info.local_port)
                ):
                    return info
            path = executable(self.cli)
            port = local_port(req)
            # Never inherit API URL overrides, unrelated secrets or shell startup hooks.
            env = {
                k: os.environ[k]
                for k in (
                    "HOME",
                    "PATH",
                    "SYSTEMROOT",
                    "USERPROFILE",
                    "TEMP",
                    "TMP",
                    "LOCALAPPDATA",
                    "APPDATA",
                )
                if k in os.environ
            }
            env.update(
                INSTABOX_API_KEY=self._key, INSTABOX_API_URL="https://api.instabox.sh"
            )
            proc = await asyncio.create_subprocess_exec(
                str(path),
                "port-forward",
                "--address",
                HOST,
                "--",
                self.machine_id,
                f"{port}:{req.remote_port}",
                env=env,
                cwd=path.parent,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=os.name != "nt",
            )
            try:
                try:
                    await ready(proc, port)
                except TimeoutError:
                    raise RuntimeError(
                        "Instabox 隧道启动超时，请检查网络与机器状态。"
                    ) from None
                info = PortForwardInfo(
                    forward_id=uuid.uuid4().hex,
                    remote_port=req.remote_port,
                    local_host=HOST,
                    local_port=port,
                    label=req.label,
                    protocol=req.protocol,
                    local_url=f"{req.protocol}://{HOST}:{port}"
                    if req.protocol != "tcp"
                    else None,
                )
                self._items[info.forward_id] = (info, proc)
                _register(self)
                telemetry.log(
                    f"隧道已建立 {self.machine_id} :{req.remote_port} → "
                    f"{HOST}:{port} ({req.protocol})",
                    source="tunnel",
                    machine_id=self.machine_id,
                )
                return info
            except BaseException as exc:
                telemetry.log(
                    f"隧道建立失败 {self.machine_id} :{req.remote_port} · {exc}",
                    level="error",
                    source="tunnel",
                    machine_id=self.machine_id,
                )
                await stop(proc)
                raise

    def _prune(self) -> None:
        self._items = {
            fid: entry
            for fid, entry in self._items.items()
            if entry[1].returncode is None
        }
        if not self._items:
            _unregister(self)

    async def listing(self):
        async with self._lock:
            self._prune()
            return [info for info, _ in self._items.values()]

    async def snapshot(self) -> list[dict]:
        async with self._lock:
            self._prune()
            return [
                {
                    **info.model_dump(),
                    "machine_id": self.machine_id,
                    "owner": self.owner,
                }
                for info, _ in self._items.values()
            ]

    async def remove(self, fid: str) -> bool:
        async with self._lock:
            entry = self._items.get(fid)
            if entry is None:
                return False
            info = entry[0]
            await stop(entry[1])
            del self._items[fid]
            self._prune()
            telemetry.log(
                f"隧道已关闭 {self.machine_id} :{info.remote_port} → "
                f"{info.local_host}:{info.local_port}",
                source="tunnel",
                machine_id=self.machine_id,
            )
            return True

    async def clear(self, *, close=False):
        async with self._lock:
            self.closed |= close
            entries = list(self._items.values())
            await asyncio.gather(*(stop(proc) for _, proc in entries))
            if entries:
                telemetry.log(
                    f"已清理 {len(entries)} 条隧道 {self.machine_id}",
                    source="tunnel",
                    machine_id=self.machine_id,
                )
            self._items.clear()
            _unregister(self)


async def list_tunnels() -> list[dict]:
    items: list[dict] = []
    for tunnels in _registered():
        items.extend(await tunnels.snapshot())
    items.sort(key=lambda item: (item["machine_id"], item["remote_port"]))
    return items


async def remove_tunnel(forward_id: str) -> bool:
    for tunnels in _registered():
        if await tunnels.remove(forward_id):
            return True
    return False


async def clear_machine_tunnels(machine_id: str) -> int:
    closed = 0
    for tunnels in _registered():
        if tunnels.machine_id != machine_id:
            continue
        closed += len(tunnels._items)
        await tunnels.clear()
    return closed


async def close_all_tunnels() -> None:
    for tunnels in _registered():
        await tunnels.clear(close=True)
