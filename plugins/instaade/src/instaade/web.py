"""JSON-RPC surface and observability queries for the Instabox WebView console."""

from __future__ import annotations

import json
import posixpath
import shlex
import time

from tobi_plugin_sdk import PortForwardRequest

from . import DEFAULT_ROOT, VERSION, monitor, runtime, selected
from .files import _protected
from .i18n import load_locales
from .ops import NO_KEY, manage, template_ids
from .ports import executable
from .telemetry import telemetry

_MACHINE_FIELDS = (
    "id",
    "name",
    "state",
    "desiredState",
    "spec",
    "createdAt",
    "updatedAt",
    "region",
    "zone",
    "hostname",
    "ip",
    "publicIp",
    "privateIp",
    "arch",
    "os",
    "templateId",
    "vcpus",
    "memMiB",
    "diskMiB",
    "persistentDiskGiB",
    "rootDiskGiB",
    "url",
    "expiresAt",
    "lastSeenAt",
)

_TAIL = r"""
import json, pathlib, sys

root, rel, limit = json.loads(sys.argv[1])
root_path = pathlib.Path(root).resolve()
target = (root_path / rel).resolve()
if root_path != target and root_path not in target.parents:
    print(json.dumps({"error": "outside"}))
    sys.exit(0)
try:
    resolved_rel = target.relative_to(root_path).as_posix()
except ValueError:
    print(json.dumps({"error": "outside"}))
    sys.exit(0)
if not root_path.is_dir():
    print(json.dumps({"error": "root"}))
    sys.exit(0)
if not target.is_file():
    print(json.dumps({"error": "missing"}))
    sys.exit(0)
st = target.stat()
with target.open("rb") as handle:
    start = max(0, st.st_size - limit)
    handle.seek(start)
    raw = handle.read(limit)
print(
    json.dumps(
        {
            "content": raw.decode("utf-8", "replace"),
            "size": st.st_size,
            "mtime": st.st_mtime,
            "truncated": start > 0,
            "rel": resolved_rel,
        }
    )
)
"""


def _key(ctx) -> str:
    return (ctx.get_secret("INSTABOX_API_KEY") or "").strip()


def _clean(exc, key: str) -> str:
    text = str(exc)
    return text.replace(key, "***") if key else text


def _fail(error: str) -> dict:
    return {"ok": False, "error": error}


def _machine_view(machine: dict) -> dict:
    data = {key: machine[key] for key in _MACHINE_FIELDS if key in machine}
    data["id"] = machine["id"]
    data["name"] = machine["name"]
    data["state"] = machine.get("state", "")
    spec = machine.get("spec")
    data["spec"] = spec if isinstance(spec, dict) else {}
    return data


def _safe_root(value) -> str | None:
    if not isinstance(value, str):
        return None
    root = value.strip()
    if (
        not root.startswith("/")
        or "\0" in root
        or ".." in root.split("/")
        or not root.strip("/")
    ):
        return None
    return posixpath.normpath("/" + root.lstrip("/"))


def _clean_rel(path) -> str:
    if not isinstance(path, str):
        raise TypeError("请填写云端项目内的相对日志路径。")
    rel = path.strip().replace("\\", "/")
    if not rel or "\0" in rel or rel.startswith("/") or ".." in rel.split("/"):
        raise ValueError("请输入 remote_root 下的相对路径，不能使用 .. 或绝对路径。")
    rel = posixpath.normpath(rel)
    if rel in (".", "") or rel.startswith("/"):
        raise ValueError("请输入具体文件的相对路径。")
    if _protected(rel):
        raise ValueError(f"受保护的敏感路径不可查看：{rel}")
    return rel


def _parse_port(value, label: str, *, optional: bool = False) -> int | None:
    if optional and value in (None, ""):
        return None
    if isinstance(value, bool):
        raise TypeError(f"{label}必须为 1–65535 的整数。")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{label}必须为 1–65535 的整数。")
        number = int(value)
    elif isinstance(value, int):
        number = value
    else:
        text = str(value if value is not None else "").strip()
        if not text.isdigit():
            raise ValueError(f"{label}必须为 1–65535 的整数。")
        number = int(text)
    if not 1 <= number <= 65535:
        raise ValueError(f"{label}必须为 1–65535 的整数。")
    return number


def _cli_ready(cli: str) -> bool:
    try:
        executable(cli)
        return True
    except (RuntimeError, ValueError, OSError):
        return False


def _tail_error(detail: str) -> str:
    return {
        "outside": "路径超出云端项目目录。",
        "root": "云端项目目录不存在，请检查插件设置 remote_root。",
        "missing": "远程日志文件不存在或不是常规文件。",
    }.get(detail, "无法读取远程日志。")


def register_web_rpcs(app, client_provider) -> None:
    state = {"last_error": "", "last_error_at": 0.0}

    def error_response(exc, key: str, *, machine_id: str = "") -> dict:
        message = _clean(exc, key)
        telemetry.log(message, level="error", source="web", machine_id=machine_id)
        return _fail(message)

    async def run_action(
        ctx,
        key: str,
        api,
        args: list[str],
        *,
        machine_id: str = "",
        close_tunnels: bool = False,
        size: str = "default",
    ) -> dict:
        try:
            message = await manage(api, key, ctx.settings, args, size=size)
            if close_tunnels and machine_id:
                closed = await runtime.close_machine_tunnels(machine_id)
                if closed:
                    message += f" · 已关闭 {closed} 条隧道"
            telemetry.log(message, source="web", machine_id=machine_id)
            return {"ok": True, "message": message}
        except (RuntimeError, ValueError, OSError) as exc:
            return error_response(exc, key, machine_id=machine_id)

    @app.rpc("locales")
    async def locales_rpc(ctx, params):
        return {"ok": True, "locales": load_locales()}

    @app.rpc("overview")
    async def overview(ctx, params):
        key = _key(ctx)
        cli = str(ctx.get_setting("instabox_cli") or "")
        payload = {
            "ok": True,
            "error": None,
            "has_key": bool(key),
            "message": "" if key else NO_KEY,
            "plugin_id": ctx.plugin_id,
            "version": VERSION,
            "server_time": time.time(),
            "selected": selected(key, ctx.settings) if key else "",
            "settings": {
                "remote_root": ctx.get_setting("remote_root") or DEFAULT_ROOT,
                "machine_id": ctx.get_setting("machine_id") or "",
                "instabox_cli": cli,
                "cli_ready": _cli_ready(cli),
            },
            "machines": [],
            "tunnels": [],
            "sessions": runtime.sessions(),
            "sync": telemetry.snapshot(),
            "samples": telemetry.latest_samples(),
            "log_seq": telemetry.last_seq(),
        }
        if key:
            try:
                api = client_provider(key)
                payload["machines"] = [
                    _machine_view(machine) for machine in await api.machines()
                ]
                payload["selected"] = selected(key, ctx.settings)
                state["last_error"] = ""
            except (RuntimeError, ValueError, OSError) as exc:
                message = _clean(exc, key)
                payload["error"] = message
                now = time.time()
                if message != state["last_error"] or now - state["last_error_at"] >= 60:
                    telemetry.log(
                        f"刷新机器列表失败：{message}",
                        level="error",
                        source="api",
                    )
                    state["last_error"] = message
                    state["last_error_at"] = now
        try:
            payload["tunnels"] = await runtime.active_tunnels()
        except (RuntimeError, OSError):
            payload["tunnels"] = []
        return payload

    @app.rpc("logs")
    async def logs(ctx, params):
        try:
            since = int(params.get("since") or 0)
            limit = int(params.get("limit") or 200)
        except (TypeError, ValueError):
            return _fail("日志参数无效。")
        entries = telemetry.logs(
            since=max(0, since),
            limit=limit,
            level=str(params.get("level") or "").strip(),
            source=str(params.get("source") or "").strip(),
            machine_id=str(params.get("machine_id") or "").strip(),
            search=str(params.get("search") or "").strip(),
        )
        return {
            "ok": True,
            "logs": entries,
            "last_seq": telemetry.last_seq(),
            "server_time": time.time(),
        }

    @app.rpc("tail")
    async def tail(ctx, params):
        key = _key(ctx)
        if not key:
            return _fail(NO_KEY)
        mid = str(params.get("machine_id") or "").strip()
        if not mid:
            return _fail("请选择目标机器。")
        try:
            rel = _clean_rel(params.get("path"))
            root = _safe_root(ctx.get_setting("remote_root")) or DEFAULT_ROOT
            limit = int(params.get("max_bytes") or 32768)
            limit = max(4096, min(65536, limit))
            api = client_provider(key)
            command = shlex.join(
                ["python3", "-c", _TAIL, json.dumps([root, rel, limit])]
            )
            code, out, err = await api.exec(mid, command, 15)
            if code:
                raise RuntimeError(
                    "读取远程日志失败"
                    + (f"：{err.strip().splitlines()[-1][:200]}" if err.strip() else "")
                )
            try:
                data = json.loads(out)
            except ValueError:
                raise RuntimeError("读取远程日志响应格式错误。") from None
            if not isinstance(data, dict):
                raise TypeError("读取远程日志响应格式错误。")
            if data.get("error"):
                return _fail(_tail_error(str(data["error"])))
            resolved_rel = str(data.get("rel") or rel)
            if _protected(resolved_rel):
                return _fail(f"受保护的敏感路径不可查看：{resolved_rel}")
            return {
                "ok": True,
                "machine_id": mid,
                "root": root,
                "path": rel,
                "content": str(data.get("content") or ""),
                "size": int(data.get("size") or 0),
                "mtime": data.get("mtime"),
                "truncated": bool(data.get("truncated")),
                "server_time": time.time(),
            }
        except (RuntimeError, ValueError, OSError, TypeError) as exc:
            return _fail(_clean(exc, key))

    @app.rpc("sample")
    async def sample(ctx, params):
        key = _key(ctx)
        if not key:
            return _fail(NO_KEY)
        mid = str(params.get("machine_id") or "").strip()
        if not mid:
            return _fail("请选择要监控的机器。")
        root = _safe_root(ctx.get_setting("remote_root")) or DEFAULT_ROOT
        try:
            api = client_provider(key)
            data = await monitor.sample_machine(api, mid, root)
            return {
                "ok": True,
                "sample": data,
                "history": telemetry.samples(mid),
            }
        except (RuntimeError, ValueError, OSError, TypeError) as exc:
            return _fail(_clean(exc, key))

    @app.rpc("options")
    async def options(ctx, params):
        key = _key(ctx)
        if not key:
            return _fail(NO_KEY)
        api = client_provider(key)
        templates = []
        templates_error = None
        sizes = []
        sizes_error = None
        max_disk_gib = None
        try:
            ids = await template_ids(api, creatable_only=True)
            templates = [{"id": item, "label": item} for item in ids]
        except (RuntimeError, ValueError, OSError) as exc:
            templates_error = _clean(exc, key)
        try:
            if hasattr(api, "workspace_limits"):
                info = await api.workspace_limits()
                available = info.get("sizes") or {}
                max_disk_gib = info.get("max_disk_gib")
            else:
                available = await api.sizes()
            for value, (cpu, mem) in available.items():
                memory = f"{mem // 1024} GiB" if mem % 1024 == 0 else f"{mem} MiB"
                sizes.append(
                    {
                        "value": value,
                        "vcpus": cpu,
                        "memMiB": mem,
                        "label": f"{cpu} vCPU · {memory}",
                    }
                )
        except (RuntimeError, ValueError, OSError) as exc:
            sizes_error = _clean(exc, key)
        return {
            "ok": True,
            "templates": templates,
            "templates_error": templates_error,
            "sizes": sizes,
            "sizes_error": sizes_error,
            "max_disk_gib": max_disk_gib,
        }

    @app.rpc("ports")
    async def ports(ctx, params):
        try:
            return {"ok": True, "tunnels": await runtime.active_tunnels()}
        except (RuntimeError, OSError) as exc:
            return _fail(str(exc))

    @app.rpc("forward")
    async def forward(ctx, params):
        key = _key(ctx)
        if not key:
            return _fail(NO_KEY)
        mid = str(params.get("machine_id") or "").strip()
        if not mid:
            return _fail("请选择目标机器。")
        try:
            remote_port = _parse_port(params.get("remote_port"), "远程端口")
            local_port = _parse_port(
                params.get("local_port"), "本地端口", optional=True
            )
            protocol = str(params.get("protocol") or "http").strip().lower()
            if protocol not in {"http", "https", "tcp"}:
                raise ValueError("协议仅支持 http、https 或 tcp。")
            label = str(params.get("label") or "").strip()[:60]
            req = PortForwardRequest(
                remote_port=remote_port,
                local_port=local_port,
                protocol=protocol,
                label=label,
            )
            api = client_provider(key)
            info = await runtime.panel_forward(
                api,
                key,
                str(ctx.get_setting("instabox_cli") or ""),
                mid,
                req,
            )
            return {
                "ok": True,
                "forward": {
                    **info.model_dump(),
                    "machine_id": mid,
                    "owner": "panel",
                },
            }
        except (RuntimeError, ValueError, OSError, TypeError) as exc:
            return error_response(exc, key, machine_id=mid)

    @app.rpc("unforward")
    async def unforward(ctx, params):
        forward_id = str(params.get("forward_id") or "").strip()
        if not forward_id or len(forward_id) > 128:
            return _fail("端口转发 ID 无效。")
        try:
            removed = await runtime.remove_any_tunnel(forward_id)
        except (RuntimeError, OSError) as exc:
            return _fail(str(exc))
        if not removed:
            return _fail("未找到该端口转发，可能已关闭。")
        return {"ok": True, "forward_id": forward_id}

    @app.rpc("select")
    async def select(ctx, params):
        key = _key(ctx)
        if not key:
            return _fail(NO_KEY)
        mid = str(params.get("machine_id") or "").strip()
        if not mid:
            return _fail("请选择机器。")
        return await run_action(
            ctx, key, client_provider(key), ["use", mid], machine_id=mid
        )

    @app.rpc("action")
    async def action(ctx, params):
        key = _key(ctx)
        if not key:
            return _fail(NO_KEY)
        mid = str(params.get("machine_id") or "").strip()
        op = str(params.get("action") or "").strip().lower()
        if not mid:
            return _fail("请选择机器。")
        if op not in {"start", "stop", "suspend", "resume"}:
            return _fail("不支持的机器操作。")
        if op == "stop" and params.get("confirm") != mid:
            message = "确认 ID 不匹配，操作已取消。"
            telemetry.log(
                message,
                level="error",
                source="web",
                machine_id=mid,
            )
            return _fail(message)
        args = [op, mid] + (["--confirm"] if op == "stop" else [])
        return await run_action(
            ctx,
            key,
            client_provider(key),
            args,
            machine_id=mid,
            close_tunnels=op in {"stop", "suspend"},
        )

    @app.rpc("create")
    async def create(ctx, params):
        key = _key(ctx)
        if not key:
            return _fail(NO_KEY)
        name = str(params.get("name") or "").strip()
        if not name:
            return _fail("请填写机器名称。")
        if len(name) > 120 or any(ch in name for ch in "\r\n\0"):
            return _fail("机器名称过长或包含无效字符。")
        template = str(params.get("template") or "").strip()
        if template == "默认":
            template = ""
        size = str(params.get("size") or "default").strip() or "default"
        args = ["create", name] + ([template] if template else [])
        return await run_action(
            ctx, key, client_provider(key), args, machine_id="", size=size
        )

    @app.rpc("rename")
    async def rename(ctx, params):
        key = _key(ctx)
        if not key:
            return _fail(NO_KEY)
        mid = str(params.get("machine_id") or "").strip()
        name = str(params.get("name") or "").strip()
        if not mid:
            return _fail("请选择机器。")
        if not name:
            return _fail("请填写机器名称。")
        if len(name) > 120 or any(ch in name for ch in "\r\n\0"):
            return _fail("机器名称过长或包含无效字符。")
        return await run_action(
            ctx,
            key,
            client_provider(key),
            ["rename", mid, name],
            machine_id=mid,
        )

    @app.rpc("resize")
    async def resize(ctx, params):
        key = _key(ctx)
        if not key:
            return _fail(NO_KEY)
        mid = str(params.get("machine_id") or "").strip()
        if not mid:
            return _fail("请选择机器。")
        raw_size = str(params.get("size") or "").strip()
        size = "" if raw_size in ("", "default") else raw_size
        raw_disk = params.get("disk_gib")
        disk_gib = None
        if raw_disk not in (None, ""):
            if isinstance(raw_disk, bool):
                return _fail("磁盘大小必须为 1–1024 GiB 的整数。")
            try:
                disk_gib = int(raw_disk)
            except (TypeError, ValueError):
                return _fail("磁盘大小必须为 1–1024 GiB 的整数。")
            if not (1 <= disk_gib <= 1024):
                return _fail("磁盘大小必须为 1–1024 GiB 的整数。")
        if not size and disk_gib is None:
            return _fail("请指定新的 CPU/内存规格或磁盘大小。")
        try:
            api = client_provider(key)
            machine = await api.resize(mid, size=size or None, disk_gib=disk_gib)
            parts = []
            if size:
                parts.append(f"spec={size}")
            if disk_gib is not None:
                parts.append(f"disk={disk_gib} GiB")
            message = f"{machine['name']} · {machine['id']} · {', '.join(parts)}"
            telemetry.log(f"已调整规格：{message}", source="web", machine_id=mid)
            return {"ok": True, "machine": _machine_view(machine), "message": message}
        except (RuntimeError, ValueError, OSError) as exc:
            return error_response(exc, key, machine_id=mid)

    @app.rpc("delete")
    async def delete(ctx, params):
        key = _key(ctx)
        if not key:
            return _fail(NO_KEY)
        mid = str(params.get("machine_id") or "").strip()
        if not mid:
            return _fail("请选择机器。")
        if params.get("confirm") != mid:
            message = "确认 ID 不匹配，操作已取消。"
            telemetry.log(
                message,
                level="error",
                source="web",
                machine_id=mid,
            )
            return _fail(message)
        return await run_action(
            ctx,
            key,
            client_provider(key),
            ["delete", mid, "--confirm"],
            machine_id=mid,
            close_tunnels=True,
        )
