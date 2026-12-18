"""Read-only remote status sampling for the Instabox WebView console."""

from __future__ import annotations

import json
import shlex
import time

from .telemetry import telemetry

_PROBE = r"""
import json, os, socket, sys, time

root = sys.argv[1]
out = {"ok": True, "ts": time.time()}

try:
    with open("/proc/loadavg") as f:
        parts = f.read().split()
    out["load"] = [float(parts[0]), float(parts[1]), float(parts[2])]
except Exception:
    out["load"] = None

try:
    with open("/proc/uptime") as f:
        out["uptime_s"] = float(f.read().split()[0])
except Exception:
    out["uptime_s"] = None

try:
    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, _, value = line.partition(":")
            mem[key] = int(value.strip().split()[0]) * 1024
    total = mem.get("MemTotal", 0)
    avail = mem.get("MemAvailable", mem.get("MemFree", 0))
    out["mem_total_bytes"] = total
    out["mem_available_bytes"] = avail
    out["mem_used_bytes"] = max(0, total - avail)
except Exception:
    out["mem_total_bytes"] = None
    out["mem_available_bytes"] = None
    out["mem_used_bytes"] = None

def cpu_stat():
    with open("/proc/stat") as f:
        parts = f.readline().split()[1:]
    vals = [int(x) for x in parts]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return idle, sum(vals)

try:
    idle1, total1 = cpu_stat()
    time.sleep(0.12)
    idle2, total2 = cpu_stat()
    dt = total2 - total1
    di = idle2 - idle1
    out["cpu_percent"] = (
        max(0.0, min(100.0, 100.0 * (dt - di) / dt)) if dt > 0 else None
    )
except Exception:
    out["cpu_percent"] = None
out["cpu_count"] = os.cpu_count() or 1

try:
    path = root if root and os.path.isdir(root) else "/"
    st = os.statvfs(path)
    out["disk"] = {
        "path": path,
        "total_bytes": st.f_blocks * st.f_frsize,
        "free_bytes": st.f_bavail * st.f_frsize,
        "used_bytes": (st.f_blocks - st.f_bavail) * st.f_frsize,
    }
except Exception:
    out["disk"] = None

try:
    procs = []
    page_size = os.sysconf("SC_PAGE_SIZE")
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            base = "/proc/" + name
            with open(base + "/comm") as f:
                comm = f.read().strip()[:120]
            rss_bytes = 0
            try:
                with open(base + "/statm") as f:
                    fields = f.read().split()
                rss_bytes = int(fields[1]) * page_size
            except Exception:
                pass
            cmd = ""
            try:
                with open(base + "/cmdline", "rb") as f:
                    raw = f.read(400).split(b"\0")
                cmd = " ".join(
                    part.decode("utf-8", "replace") for part in raw if part
                )[:200]
            except Exception:
                pass
            procs.append(
                {
                    "pid": int(name),
                    "name": comm,
                    "rss_bytes": rss_bytes,
                    "cmd": cmd,
                }
            )
        except Exception:
            continue
    out["process_count"] = len(procs)
    procs.sort(key=lambda item: item["rss_bytes"], reverse=True)
    out["top_processes"] = procs[:8]
except Exception:
    out["process_count"] = None
    out["top_processes"] = []

try:
    out["hostname"] = socket.gethostname()
except Exception:
    out["hostname"] = ""

print(json.dumps(out))
"""


def clean_root(root: str | None) -> str:
    value = (root or "").strip()
    if (
        not value
        or not value.startswith("/")
        or "\0" in value
        or ".." in value.split("/")
    ):
        return "/"
    return value


async def sample_machine(api, machine_id: str, root: str | None = None) -> dict:
    machine = await api.machine(machine_id)
    if machine.get("state") != "running":
        raise RuntimeError("机器尚未运行，无法采样状态。")
    target = clean_root(root)
    command = shlex.join(["python3", "-c", _PROBE, target])
    code, out, err = await api.exec(machine_id, command, 12)
    if code:
        detail = (err or out or "").strip().splitlines()
        raise RuntimeError("状态采样失败" + (f"：{detail[-1][:200]}" if detail else ""))
    try:
        data = json.loads(out)
    except ValueError:
        raise RuntimeError("状态采样响应格式错误") from None
    if not isinstance(data, dict):
        raise TypeError("状态采样响应格式错误")
    sample = {
        "ok": bool(data.get("ok", True)),
        "ts": time.time(),
        "machine_id": machine_id,
        "root": target,
        "hostname": str(data.get("hostname") or "")[:120],
        "load": data.get("load"),
        "uptime_s": data.get("uptime_s"),
        "cpu_percent": data.get("cpu_percent"),
        "cpu_count": data.get("cpu_count"),
        "mem_total_bytes": data.get("mem_total_bytes"),
        "mem_used_bytes": data.get("mem_used_bytes"),
        "mem_available_bytes": data.get("mem_available_bytes"),
        "disk": data.get("disk"),
        "process_count": data.get("process_count"),
        "top_processes": data.get("top_processes") or [],
    }
    telemetry.add_sample(machine_id, sample)
    return sample
