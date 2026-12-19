"""Shared Instabox machine operations used by the command and WebView RPCs."""

from . import choose, selected

HELP = """/instabox list | templates | use ID | start ID | suspend ID | resume ID
/instabox create NAME [TEMPLATE] | rename ID NAME | resize ID [--size VCPUS:MEM_MIB] [--disk GIB]
/instabox stop ID --confirm | delete ID --confirm
新建、启动、恢复与扩容可能计费。停止将丢失运行中进程，删除不可撤销。
选用后请新建完全访问会话，选择 instabox 后端。"""
NO_KEY = "在插件设置中保存 INSTABOX_API_KEY，然后重新加载插件。请勿在聊天中发送密钥。"


def _parse_resize_flags(flags: list[str]) -> tuple[str | None, int | None]:
    size: str | None = None
    disk_gib: int | None = None
    idx = 0
    while idx < len(flags):
        flag = flags[idx]
        if flag == "--size" and idx + 1 < len(flags):
            size = flags[idx + 1].strip()
            idx += 2
        elif flag == "--disk" and idx + 1 < len(flags):
            raw = flags[idx + 1].strip()
            try:
                disk_gib = int(raw)
            except ValueError:
                raise ValueError("磁盘大小必须为 1–1024 GiB 的整数。") from None
            idx += 2
        else:
            raise ValueError(HELP)
    if not size and disk_gib is None:
        raise ValueError(HELP)
    return size, disk_gib


async def template_ids(api, *, creatable_only=False):
    # Creation sends only templateId, so repeated IDs are the same choice.
    return list(
        dict.fromkeys(
            item["id"]
            for item in await api.templates()
            if item["id"]
            and not item.get("hidden")
            and (not creatable_only or item.get("creatable", True))
        )
    )


async def manage(api, key, settings, args, *, size="default"):
    match args:
        case ["list"]:
            mid = selected(key, settings)
            return (
                "\n".join(
                    f"{'✓ ' if m['id'] == mid else ''}{m['name']} · {m['id']} · {m['state']}"
                    for m in await api.machines()
                )
                or "暂无机器"
            )
        case ["templates"]:
            return "\n".join(await template_ids(api)) or "暂无模板"
        case ["use", mid]:
            machine = await api.machine(mid)
            if machine["state"] != "running":
                raise ValueError("请先启动或恢复机器。")
            choose(key, machine["id"])
            return f"新会话将使用 {machine['id']}，已有会话不变。"
        case ["create", name, *template] if name and len(template) <= 1:
            machine = await api.create(name, *template, size=size)
        case ["rename", mid, name] if name:
            machine = await api.rename(mid, name)
        case ["resize", mid, *flags] if flags:
            size_opt, disk_opt = _parse_resize_flags(flags)
            machine = await api.resize(mid, size=size_opt, disk_gib=disk_opt)
        case ["delete", mid, "--confirm"]:
            await api.delete(mid)
            if selected(key, settings) == mid:
                choose(key, "")
            return f"已删除 {mid}"
        case ["stop", mid, "--confirm"]:
            machine = await api.action(mid, "stop")
        case [op, mid] if op in {"start", "suspend", "resume"}:
            machine = await api.action(mid, op)
        case _:
            raise ValueError(HELP)
    return f"{machine['name']} · {machine['id']} · {machine['state']}"
