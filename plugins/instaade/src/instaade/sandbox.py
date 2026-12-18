"""Thread-bound sessions on user-selected, persistent Instabox machines."""

from __future__ import annotations

import asyncio
import json
import math
import posixpath
import re
import shlex
import time
import uuid
from typing import ClassVar

from tobi_plugin_sdk import (
    CheckpointRef,
    ExecRequest,
    ExecResult,
    GitDiff,
    GitStatus,
    SandboxBackend,
    SandboxSession,
    SandboxSessionInfo,
    SandboxTarget,
    SessionCreateRequest,
)

from . import DEFAULT_ROOT, runtime, selected
from .api import Client
from .files import RemoteFiles
from .ports import Tunnels
from .pty import Ptys
from .telemetry import telemetry

# A separate process group keeps timeout/cancellation scoped to one command.
# No PID from the remote filesystem is ever used as a kill target.
_RUN = """
import json, os, signal, subprocess, sys, time
argv, cwd, seconds, marker = json.loads(sys.argv[1])
env = json.loads(os.environ.pop('TOBI_EXEC_ENV', '{}'))
p = subprocess.Popen(argv, env={**os.environ, **env}, cwd=cwd, start_new_session=True)
end = time.monotonic() + seconds
try:
    while p.poll() is None:
        if os.path.exists(marker) or time.monotonic() >= end:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            sys.exit(130 if os.path.exists(marker) else 124)
        time.sleep(.05)
    sys.exit(p.returncode if p.returncode >= 0 else 128 - p.returncode)
finally:
    if os.path.exists(marker): os.unlink(marker)
"""

# Git reports a missing repository as exit 128 "fatal: not a git repository"
# (status) or exit 129 "warning: Not a git repository" (diff usage). The
# harness contract (turn checkpoints, Changes pane) expects graceful empty
# metadata there instead of an error, so only these exact failures are tolerated.
_NOT_REPO = re.compile(r"not a git (?:repository|work tree)", re.IGNORECASE)
_NOT_REPO_TTL = 60.0


class Session(RemoteFiles, SandboxSession):
    backend_id = "instabox"

    def __init__(
        self,
        api: Client,
        machine_id: str,
        workspace: str,
        root: str,
        *,
        api_key="",
        cli="",
        thread_id="",
    ):
        self.session_id = f"instabox-{uuid.uuid4().hex}"
        self.tunnels = Tunnels(
            machine_id, api_key, cli, owner=f"session:{self.session_id}"
        )
        self.api = api
        self.machine_id = machine_id
        self.ptys = Ptys(self)
        self.root = root
        self.workspace = workspace
        self.thread_id = thread_id
        self.created_at = time.time()
        self.closed = False
        self.running: dict[str, str] = {}
        self._not_repo_until = 0.0

    def info(self, machine: dict) -> SandboxSessionInfo:
        state = machine.get("state")
        states = {
            "running": "ready",
            "suspended": "suspended",
            "stopped": "suspended",
            "failed": "error",
            "error": "error",
            "deleted": "destroyed",
        }
        return SandboxSessionInfo(
            session_id=self.session_id,
            backend_id=self.backend_id,
            state="destroyed" if self.closed else states.get(state, "starting"),
            workspace_handle=f"instabox://{self.machine_id}{self.root}",
            detail=f"{self.machine_id} · {state} · {self.root}",
            **self.detected_fs_capabilities(),
        )

    async def status(self):
        return self.info({} if self.closed else await self.api.machine(self.machine_id))

    async def suspend(self):
        if self.closed:
            raise RuntimeError("会话已关闭")
        machine = await self.api.action(self.machine_id, "suspend")
        telemetry.log(
            f"会话暂停 {self.machine_id}",
            source="session",
            machine_id=self.machine_id,
        )
        await self.ptys.clear()
        await self.tunnels.clear()
        return self.info(machine)

    async def resume(self):
        if self.closed:
            raise RuntimeError("会话已关闭")
        machine = await self.api.machine(self.machine_id)
        action = {"stopped": "start", "suspended": "resume"}.get(machine["state"])
        if action:
            telemetry.log(
                f"会话恢复 {self.machine_id} ({action})",
                source="session",
                machine_id=self.machine_id,
            )
        return self.info(
            await self.api.action(self.machine_id, action) if action else machine
        )

    async def port_forward(self, req):
        return await self.tunnels.forward(req)

    async def port_list(self):
        return await self.tunnels.listing()

    async def port_unforward(self, forward_id):
        return await self.tunnels.remove(forward_id)

    async def pty_open(self, req):
        return await self.ptys.open(req)

    async def pty_write(self, pty_id: str, data: str) -> None:
        await self.ptys.write(pty_id, data)

    async def pty_resize(self, pty_id: str, cols: int, rows: int) -> None:
        self.ptys.resize(pty_id, cols, rows)

    async def pty_close(self, pty_id: str) -> bool:
        return await self.ptys.close(pty_id)

    async def destroy(self):
        self.closed = True
        await self.ptys.clear()
        await self.tunnels.clear(close=True)
        runtime.unregister_session(self.session_id)
        telemetry.log(
            f"会话关闭 {self.machine_id} · {self.root}",
            source="session",
            machine_id=self.machine_id,
        )
        await asyncio.gather(
            *(self.cancel(k) for k in list(self.running)), return_exceptions=True
        )

    async def cancel(self, exec_id: str) -> bool:
        marker = self.running.get(exec_id)
        if not marker:
            return False
        code, _, _ = await self.api.exec(self.machine_id, f"set -C; : > {marker}", 10)
        return code == 0

    async def exec(self, req: ExecRequest) -> ExecResult:
        if self.closed:
            raise RuntimeError("会话已关闭")
        argv = req.argv or (["bash", "-c", req.command] if req.command else [])
        if not argv:
            return ExecResult()
        # A workspace can become a repository mid-session (git init/clone);
        # drop the non-repo cache so the next checkpoint sees it.
        if "git init" in " ".join(argv) or "git clone" in " ".join(argv):
            self._not_repo_until = 0.0
        seconds = req.timeout_s if req.timeout_s is not None else 120
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("timeout_s 必须大于零")
        ident = req.exec_id or uuid.uuid4().hex
        if ident in self.running:
            raise ValueError("重复 exec_id")
        marker = f"/tmp/tobi-cancel-{uuid.uuid4().hex}"
        payload = [argv, self.resolve(req.cwd or "."), seconds, marker]
        command = shlex.join(["python3", "-c", _RUN, json.dumps(payload)])
        start = time.monotonic()
        self.running[ident] = marker
        try:
            code, out, err = await self.api.exec(
                self.machine_id,
                command,
                math.ceil(seconds) + 5,
                envs={"TOBI_EXEC_ENV": json.dumps(req.env)},
            )
        except asyncio.CancelledError:
            await asyncio.gather(self.cancel(ident), return_exceptions=True)
            raise
        finally:
            self.running.pop(ident, None)
        return ExecResult(
            exit_code=code,
            stdout=out,
            stderr=err,
            timed_out=code == 124,
            duration_s=time.monotonic() - start,
        )

    async def git(self, *args: str) -> str:
        result = await self.exec(
            ExecRequest(argv=["git", "--no-optional-locks", *args])
        )
        if result.exit_code:
            raise RuntimeError(result.stderr.strip() or "Git 命令失败")
        self._not_repo_until = 0.0
        return result.stdout

    async def _git_optional(self, *args: str) -> str | None:
        """Git output, or None when the workspace is not a Git repository.

        ``turn.start`` takes its checkpoint through ``git_status`` without a
        try/except, so a missing repository must degrade to empty metadata.
        Every other Git failure (permissions, bad revision, corruption) still
        raises.
        """
        result = await self.exec(
            ExecRequest(argv=["git", "--no-optional-locks", *args])
        )
        if not result.exit_code:
            self._not_repo_until = 0.0
            return result.stdout
        if result.exit_code in (128, 129) and _NOT_REPO.search(result.stderr):
            self._not_repo_until = time.monotonic() + _NOT_REPO_TTL
            return None
        raise RuntimeError(result.stderr.strip() or "Git 命令失败")

    async def _inside_work_tree(self) -> bool | None:
        """True/False when git can answer, None when the probe is inconclusive."""
        result = await self.exec(
            ExecRequest(
                argv=[
                    "git",
                    "--no-optional-locks",
                    "rev-parse",
                    "--is-inside-work-tree",
                ]
            )
        )
        if not result.exit_code:
            return result.stdout.strip() == "true"
        if result.exit_code == 128 and _NOT_REPO.search(result.stderr):
            return False
        return None

    async def git_status(self):
        if time.monotonic() < self._not_repo_until:
            return GitStatus()
        raw = await self._git_optional("status", "--porcelain=v1", "-z", "--branch")
        if raw is None:
            return GitStatus()
        header, *entries = raw.rstrip("\0").split("\0")
        result = GitStatus(
            branch=header.removeprefix("## ").split("...")[0],
            raw=raw.replace("\0", "\n"),
        )
        items = iter(entries)
        for entry in items:
            x, y, name = entry[0], entry[1], entry[3:]
            result.clean = False
            if x == "?":
                result.untracked.append(name)
                continue
            if x != " ":
                result.staged.append(name)
            if y != " ":
                result.modified.append(name)
            if x in "RC" or y in "RC":
                next(items, None)
        return result

    async def git_diff(self, *, staged=False, path=None, base=None):
        if time.monotonic() < self._not_repo_until:
            return GitDiff()
        flags = ["diff", "--no-ext-diff", "--no-textconv"]
        if staged:
            flags.append("--cached")
        tail = []
        if base:
            if not re.fullmatch(r"[\w./~^@]+[\w./~^@-]*", base):
                raise ValueError("无效的 Git 基准")
            tail.append(base)
        tail.append("--")
        if path:
            tail.append(self.resolve(path))
        try:
            diff = await self._git_optional(*flags, *tail)
        except RuntimeError:
            # Outside a repository git diff falls into --no-index mode, which
            # rejects --cached before printing the not-a-repository warning.
            if await self._inside_work_tree() is False:
                return GitDiff()
            raise
        if diff is None:
            return GitDiff()
        files = await self._git_optional(*flags, "--name-only", "-z", *tail)
        if files is None:
            return GitDiff()
        return GitDiff(diff=diff, files=files.rstrip("\0").split("\0") if files else [])

    async def checkpoint_create(self, turn_id: str) -> CheckpointRef:
        """Single-round-trip git-tree checkpoint; empty ref when impossible.

        The harness prefers this native path over its own fallback, which
        would cost several remote round trips (git status, add, write-tree,
        update-ref) on every ``turn.start``.
        """
        ref = ""
        if (
            re.fullmatch(r"[A-Za-z0-9_-]{1,128}", turn_id or "")
            and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.thread_id or "")
            and time.monotonic() >= self._not_repo_until
        ):
            name = f"refs/tobi/checkpoints/{self.thread_id}/{turn_id}"
            idx = f".git/tobi-ckpt-{turn_id}.index"
            script = (
                f"idx={shlex.quote(idx)} && "
                f'GIT_INDEX_FILE="$idx" git --no-optional-locks add -A && '
                f'tree="$(GIT_INDEX_FILE="$idx" git --no-optional-locks write-tree)" && '
                f'git --no-optional-locks update-ref {shlex.quote(name)} "$tree" && '
                f'rm -f "$idx" && printf %s "$tree"'
            )
            result = await self.exec(ExecRequest(command=script, timeout_s=30))
            if result.exit_code == 0 and result.stdout.strip():
                ref = name
                self._not_repo_until = 0.0
            elif result.exit_code in (128, 129) and _NOT_REPO.search(result.stderr):
                self._not_repo_until = time.monotonic() + _NOT_REPO_TTL
            else:
                telemetry.log(
                    f"检查点创建失败 {self.machine_id} · "
                    f"{(result.stderr.strip() or '未知错误')[:160]}",
                    level="warn",
                    source="session",
                    machine_id=self.machine_id,
                )
        return CheckpointRef(
            checkpoint_id=ref,
            turn_id=turn_id,
            strategy="git_tree",
            created_at=time.time() if ref else None,
        )

    async def checkpoint_restore(self, checkpoint_id: str) -> bool:
        if not re.fullmatch(
            r"refs/tobi/checkpoints/[A-Za-z0-9_./-]{1,256}", checkpoint_id or ""
        ):
            return False
        script = (
            f'tree="$(git --no-optional-locks rev-parse --verify '
            f'{shlex.quote(checkpoint_id + "^{tree}")})" && '
            f'git --no-optional-locks read-tree --reset -u "$tree"'
        )
        result = await self.exec(ExecRequest(command=script, timeout_s=30))
        return result.exit_code == 0


class InstaboxBackend(SandboxBackend):
    backend_id = "instabox"
    supported_policies: ClassVar[list[str]] = ["danger-full-access"]
    supports_suspend_resume = True
    supports_port_forward = True
    supports_pty = True
    supports_apply_patch = False
    supports_grep = supports_glob = True

    async def list_targets(
        self, workspace_root: str | None = None
    ) -> list[SandboxTarget]:
        """Advertise machines as selectable targets for the New Conversation picker.

        The chosen target's ``config`` flows back into ``create_session`` as
        ``sandbox_config``, so ``machine_id`` here matches what the session
        factory already reads first.
        """
        key = self.secrets.get("INSTABOX_API_KEY", "")
        if not key:
            return []
        try:
            machines = await Client(key).machines()
        except (RuntimeError, ValueError, OSError) as exc:
            telemetry.log(
                f"沙箱目标列表获取失败 · {str(exc).replace(key, '***')[:200]}",
                level="warn",
                source="api",
            )
            return []
        default_mid = selected(key, self.settings)
        targets: list[SandboxTarget] = []
        for machine in machines:
            mid = machine["id"]
            spec = machine.get("spec") or {}
            cpu, mem = spec.get("vcpus"), spec.get("memMiB")
            detail = (
                f"{cpu} vCPU · {mem} MiB"
                if type(cpu) is int and type(mem) is int
                else ""
            )
            targets.append(
                SandboxTarget(
                    target_id=mid,
                    label=machine.get("name") or mid,
                    description=detail or None,
                    status=machine.get("state") or None,
                    config={"machine_id": mid},
                    is_default=mid == default_mid,
                )
            )
        return targets

    async def create_session(self, req: SessionCreateRequest) -> Session:
        if req.policy not in self.supported_policies:
            raise PermissionError(
                "Instabox 仅支持完全访问云端机器，请在新会话选择完全访问。"
            )
        key = self.secrets.get("INSTABOX_API_KEY", "")
        if not key:
            raise ValueError("请在插件设置中填写 INSTABOX_API_KEY")
        mid = req.config.get("machine_id") or selected(key, self.settings)
        if not mid:
            raise ValueError("请先在 Instabox 侧栏选用一台机器，或配置默认机器 ID。")
        root = (
            req.config.get("remote_root")
            or self.settings.get("remote_root")
            or DEFAULT_ROOT
        )
        if (
            not root.startswith("/")
            or ".." in root.split("/")
            or not root.strip("/")
            or "\0" in root
        ):
            raise ValueError("请输入云端项目绝对路径，不能使用根目录或 ..")
        root = posixpath.normpath("/" + root.lstrip("/"))
        if root == "/":
            raise ValueError("不能使用根目录")
        api = Client(key)
        # Fast path: one round trip. The exec check verifies liveness, the
        # directory and python3/bash together; machine() is only consulted
        # on failure to name the precise cause. A recent success is cached
        # so repeat session creation costs zero round trips.
        if not runtime.health_cached(mid, root):
            check = (
                f"command -v python3 && command -v bash && cd -- {shlex.quote(root)}"
            )
            code, _, _ = await api.exec(mid, check, 15)
            if code:
                machine = await api.machine(mid)
                if machine["state"] != "running":
                    raise RuntimeError(
                        f"{mid} 尚未运行，请先在 Instabox 面板启动或恢复机器。"
                    )
                raise RuntimeError(
                    f"请检查云端目录 {root} 是否存在，以及是否安装 python3 和 bash。"
                )
            runtime.mark_health(mid, root)
        session = Session(
            api,
            mid,
            req.workspace_root,
            root,
            api_key=key,
            cli=self.settings.get("instabox_cli") or "",
            thread_id=req.thread_id,
        )
        runtime.register_session(session)
        telemetry.log(
            f"会话已连接 {mid} · {root}",
            source="session",
            machine_id=mid,
        )
        return session
