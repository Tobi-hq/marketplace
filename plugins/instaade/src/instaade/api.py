"""Small Instabox v1 client. No redirects or implicit mutation retries."""

import asyncio
import http.client
import json
import re
import time
import uuid
from urllib.parse import urlencode


class InvalidResponse(RuntimeError):
    """The service returned a response outside the v1 contract."""


def segment(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
        raise ValueError("无效的 Instabox ID")
    return value


def machine_data(data):
    if not isinstance(data, dict) or not all(
        isinstance(data.get(k), str) for k in ("id", "name", "state")
    ):
        raise RuntimeError("Instabox 返回的机器数据不完整")
    segment(data["id"])
    return data


class Client:
    def __init__(self, key: str):
        if not key.isascii() or not key.isprintable() or not key.strip():
            raise ValueError("请检查 INSTABOX_API_KEY")
        self._key = key.strip()

    def _send(self, method, path, body=None, *, confirm=None, timeout=35):
        headers = {"Authorization": "Bearer " + self._key, "Accept": "application/json"}
        # ssh-token issuance is documented as taking no Idempotency-Key.
        if method != "GET" and not path.endswith("/exec") and "/ssh-tokens" not in path:
            headers["Idempotency-Key"] = str(uuid.uuid4())
        if confirm:
            headers["X-Confirm-Delete"] = confirm
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body).encode()
        conn = http.client.HTTPSConnection("api.instabox.sh", timeout=timeout)
        try:
            conn.request(method, "/v1/" + path, payload, headers)
            response = conn.getresponse()
            raw = response.read(16 * 1024 * 1024 + 1)
            if not 200 <= response.status < 300:
                reason = {
                    401: "密钥无效",
                    403: "权限不足",
                    404: "资源不存在",
                    409: "状态冲突",
                    429: "请求过于频繁，请稍后重试",
                }.get(response.status, "请求失败，请刷新机器状态")
                detail = ""
                if raw:
                    try:
                        err_body = json.loads(raw)
                        if isinstance(err_body, dict):
                            raw_msg = err_body.get("message") or (
                                (err_body.get("error") or {}).get("message")
                                if isinstance(err_body.get("error"), dict)
                                else err_body.get("error")
                            )
                            if isinstance(raw_msg, str) and raw_msg.strip():
                                detail = " · " + raw_msg.strip().replace(
                                    self._key, "***"
                                )[:240]
                    except (ValueError, UnicodeError):
                        pass
                raise RuntimeError(f"Instabox HTTP {response.status} · {reason}{detail}")
            if not raw:
                return {}
            if len(raw) > 16 * 1024 * 1024:
                raise RuntimeError("Instabox 响应过大，请减少输出")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise InvalidResponse("Instabox 响应格式错误")
            return data
        except (OSError, http.client.HTTPException) as exc:
            raise RuntimeError(
                "Instabox 连接中断或超时，请先刷新确认操作结果。"
            ) from exc
        except (ValueError, UnicodeError):
            raise RuntimeError("Instabox 响应格式错误") from None
        finally:
            conn.close()

    async def request(self, *args, **kwargs):
        return await asyncio.to_thread(self._send, *args, **kwargs)

    async def machines(self):
        machines, seen = [], set()
        query = {"limit": 50}
        while True:
            page = await self.request("GET", "machines?" + urlencode(query))
            if not isinstance(page.get("machines"), list):
                raise InvalidResponse("Instabox 未返回机器列表")
            machines.extend(machine_data(m) for m in page["machines"])
            cursor = page.get("nextCursor")
            if not cursor:
                return machines
            if not isinstance(cursor, str) or cursor in seen:
                raise RuntimeError("Instabox 分页游标异常")
            seen.add(cursor)
            query["cursor"] = cursor

    async def templates(self):
        data = await self.request("GET", "templates")
        items = data.get("templates")
        if not isinstance(items, list) or not all(
            isinstance(t, dict) and isinstance(t.get("id"), str) for t in items
        ):
            raise RuntimeError("Instabox 未返回模板列表")
        return items

    async def machine(self, mid):
        data = machine_data(await self.request("GET", "machines/" + segment(mid)))
        if data["id"] != mid:
            raise RuntimeError("机器 ID 与请求不符")
        return data

    async def wait(self, op, *, deleted=False):
        deadline = time.monotonic() + 180
        op_id = segment(op.get("id"))
        while op.get("state") != "succeeded":
            if op.get("state") in {"failed", "cancelled", "canceled"}:
                error = op.get("error") or {}
                detail = error.get("message") if isinstance(error, dict) else None
                raise RuntimeError(
                    f"Instabox {op_id}: {str(detail or '操作失败').replace(self._key, '***')[:300]}"
                )
            if time.monotonic() >= deadline:
                raise RuntimeError(f"操作 {op_id} 等待超时，请刷新确认，勿重复提交。")
            op = await self.request("GET", f"operations/{op_id}?wait=25s")
            if op.get("state") not in ("succeeded", "failed"):
                await asyncio.sleep(0.5)
        if deleted:
            return None
        if op.get("machine"):
            return machine_data(op["machine"])
        return await self.machine(op.get("machineId"))

    async def workspace_limits(self) -> dict:
        # API keys are scoped to one workspace. Never combine multiple plans.
        orgs = (await self.request("GET", "orgs")).get("orgs")
        if (
            not isinstance(orgs, list)
            or len(orgs) != 1
            or not isinstance(orgs[0], dict)
        ):
            raise InvalidResponse("无法确定当前工作区")
        org = orgs[0]
        specs = org.get("allowedSpecs")
        if not isinstance(specs, list):
            raise InvalidResponse("工作区未返回可用规格")
        sizes = {}
        for spec in specs:
            if not isinstance(spec, dict) or spec.get("gpus") or spec.get("gpuType"):
                continue
            cpu, mem = spec.get("vcpus"), spec.get("memMiB")
            if all(type(n) is int and n > 0 for n in (cpu, mem)):
                sizes[f"{cpu}:{mem}"] = (cpu, mem)
        limits = org.get("limits") if isinstance(org.get("limits"), dict) else {}
        max_disk = limits.get("maxDiskGiB")
        if type(max_disk) is not int or max_disk <= 0:
            max_disk = None
        return {"sizes": sizes, "max_disk_gib": max_disk}

    async def sizes(self) -> dict[str, tuple[int, int]]:
        return (await self.workspace_limits())["sizes"]

    async def create(self, name, template="", *, size="default"):
        body = {"name": name}
        if template:
            body["templateId"] = template
        if size != "default":
            allowed = await self.sizes()
            if not isinstance(size, str) or size not in allowed:
                raise ValueError("所选规格不可用，未创建机器，请重新选择。")
            body["vcpus"], body["memMiB"] = allowed[size]
        return await self.wait(await self.request("POST", "machines", body))

    async def resize(self, mid, *, size=None, disk_gib=None):
        body = {}
        limits = None
        if size and size != "default":
            limits = await self.workspace_limits()
            allowed = limits["sizes"]
            if not isinstance(size, str) or size not in allowed:
                raise ValueError("所选规格不可用，请重新选择工作区允许的规格。")
            body["vcpus"], body["memMiB"] = allowed[size]
        if disk_gib is not None:
            if type(disk_gib) is not int or not (1 <= disk_gib <= 1024):
                raise ValueError("磁盘大小必须为 1–1024 GiB 的整数。")
            if limits is None:
                try:
                    limits = await self.workspace_limits()
                except (RuntimeError, ValueError):
                    limits = {}
            max_disk = limits.get("max_disk_gib") if isinstance(limits, dict) else None
            if max_disk is not None and disk_gib > max_disk:
                raise ValueError(f"磁盘大小超出当前工作区上限（最大 {max_disk} GiB）。")
            body["persistentDiskGiB"] = disk_gib
        if not body:
            raise ValueError("请指定新的 CPU/内存规格或磁盘大小。")
        data = await self.request("PATCH", "machines/" + segment(mid), body)
        return machine_data(data) if "name" in data else await self.wait(data)

    async def rename(self, mid, name):
        data = await self.request("PATCH", "machines/" + segment(mid), {"name": name})
        return machine_data(data) if "name" in data else await self.wait(data)

    async def action(self, mid, action):
        if action not in {"start", "stop", "resume", "suspend"}:
            raise ValueError("不支持的机器操作")
        return await self.wait(
            await self.request("POST", f"machines/{segment(mid)}/{action}", {})
        )

    async def delete(self, mid):
        op = await self.request("DELETE", "machines/" + segment(mid), confirm=mid)
        await self.wait(op, deleted=True)

    async def exec(self, mid, command, timeout=60, *, envs=None):
        body = {"cmd": command, "timeoutSeconds": timeout, "noHistory": True}
        if envs:
            body["envs"] = envs
        data = await self.request(
            "POST", f"machines/{segment(mid)}/exec", body, timeout=timeout + 10
        )
        code = 124 if data.get("timedOut") else data.get("exitCode")
        out, err = data.get("stdout", ""), data.get("stderr", "")
        if (
            not isinstance(code, int)
            or not isinstance(out, str)
            or not isinstance(err, str)
        ):
            raise InvalidResponse("Instabox 命令响应不完整")
        return code, out, err

    async def ssh_token(self, mid, ttl_seconds=3600):
        """Issue a short-lived SSH token; the token string is a login name."""
        data = await self.request(
            "POST",
            f"machines/{segment(mid)}/ssh-tokens",
            {"name": "tobi-pty", "ttlSeconds": int(ttl_seconds)},
        )
        token = {
            k: data.get(k)
            for k in ("id", "host", "port", "token", "hostKeyFingerprint")
        }
        if (
            not all(
                isinstance(token[k], str) and token[k]
                for k in ("id", "host", "token", "hostKeyFingerprint")
            )
            or type(token["port"]) is not int
        ):
            raise InvalidResponse("Instabox SSH 令牌响应不完整")
        return token

    async def revoke_ssh_token(self, mid, token_id):
        """Revoke one token; repeated revocation succeeds (204, empty body)."""
        await self.request(
            "DELETE", f"machines/{segment(mid)}/ssh-tokens/{segment(token_id)}"
        )
