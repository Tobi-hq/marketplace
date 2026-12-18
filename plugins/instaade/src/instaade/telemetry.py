"""Bounded in-memory observability for the Instabox WebView console."""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque

MAX_LOGS = 600
MAX_TRANSFERS = 160
MAX_SAMPLES = 90
LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}


def _blank_stats() -> dict[str, float | int]:
    return {
        "files_read": 0,
        "bytes_read": 0,
        "files_written": 0,
        "bytes_written": 0,
        "files_deleted": 0,
        "errors": 0,
        "last_activity": None,
    }


class Telemetry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._seq = 0
        self._logs: deque[dict] = deque(maxlen=MAX_LOGS)
        self._transfers: deque[dict] = deque(maxlen=MAX_TRANSFERS)
        self._active: dict[str, dict] = {}
        self._stats: dict[str, dict] = {}
        self._samples: dict[str, deque[dict]] = {}

    def reset(self) -> None:
        with self._lock:
            self._seq = 0
            self._logs.clear()
            self._transfers.clear()
            self._active.clear()
            self._stats.clear()
            self._samples.clear()

    def log(
        self,
        message: str,
        *,
        level: str = "info",
        source: str = "plugin",
        machine_id: str = "",
    ) -> dict:
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts": time.time(),
                "level": level if level in LEVELS else "info",
                "source": str(source or "plugin")[:32],
                "machine_id": str(machine_id or ""),
                "message": str(message)[:2000],
            }
            self._logs.append(entry)
            return dict(entry)

    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def logs(
        self,
        *,
        since: int = 0,
        limit: int = 200,
        level: str = "",
        source: str = "",
        machine_id: str = "",
        search: str = "",
    ) -> list[dict]:
        limit = max(1, min(int(limit or 200), 500))
        try:
            floor = max(0, int(since or 0))
        except (TypeError, ValueError):
            floor = 0
        needle = search.casefold()
        with self._lock:
            items = [dict(entry) for entry in self._logs]
        result = []
        for entry in items:
            if entry["seq"] <= floor:
                continue
            if level and entry["level"] != level:
                continue
            if source and entry["source"] != source:
                continue
            if machine_id and entry["machine_id"] != machine_id:
                continue
            if needle and needle not in entry["message"].casefold():
                continue
            result.append(entry)
        if not floor:
            return result[-limit:]
        return result[:limit]

    def transfer_begin(
        self,
        *,
        machine_id: str,
        session_id: str,
        op: str,
        path: str,
        direction: str = "",
        total: int = 0,
        source: str = "proxy",
    ) -> str:
        tid = "tr_" + uuid.uuid4().hex[:10]
        now = time.time()
        record = {
            "id": tid,
            "machine_id": machine_id,
            "session_id": session_id,
            "op": op,
            "path": str(path)[:500],
            "direction": direction,
            "bytes_done": 0,
            "bytes_total": max(0, int(total or 0)),
            "state": "active",
            "started_at": now,
            "ended_at": None,
            "error": None,
            "source": source,
        }
        with self._lock:
            self._active[tid] = record
        return tid

    def transfer_progress(self, tid: str, done: int, total: int | None = None) -> None:
        with self._lock:
            record = self._active.get(tid)
            if record is None:
                return
            record["bytes_done"] = max(0, int(done))
            if total is not None:
                record["bytes_total"] = max(0, int(total))

    def transfer_end(
        self,
        tid: str,
        *,
        ok: bool = True,
        error: str = "",
        bytes_done: int | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            record = self._active.pop(tid, None)
            if record is None:
                return
            if bytes_done is not None:
                record["bytes_done"] = max(0, int(bytes_done))
            record["state"] = "done" if ok else "error"
            record["ended_at"] = now
            record["error"] = str(error)[:300] if error else None
            self._transfers.append(record)
            stats = self._stats.setdefault(record["machine_id"], _blank_stats())
            stats["last_activity"] = now
            if not ok:
                stats["errors"] += 1
            elif record["op"] == "read":
                stats["files_read"] += 1
                stats["bytes_read"] += record["bytes_done"]
            elif record["op"] == "write":
                stats["files_written"] += 1
                stats["bytes_written"] += record["bytes_done"]
            elif record["op"] == "delete":
                stats["files_deleted"] += 1

    def snapshot(self, *, machine_id: str = "") -> dict:
        with self._lock:
            active = [
                dict(record)
                for record in self._active.values()
                if not machine_id or record["machine_id"] == machine_id
            ]
            recent = [
                dict(record)
                for record in list(self._transfers)[-80:]
                if not machine_id or record["machine_id"] == machine_id
            ]
            stats = {
                key: dict(value)
                for key, value in self._stats.items()
                if not machine_id or key == machine_id
            }
        totals = _blank_stats()
        for entry in stats.values():
            for key in totals:
                if key == "last_activity":
                    if entry.get(key) and (
                        not totals.get(key) or entry[key] > totals[key]
                    ):
                        totals[key] = entry[key]
                else:
                    totals[key] += entry[key]
        active.sort(key=lambda item: item["started_at"])
        recent.sort(key=lambda item: item.get("ended_at") or 0, reverse=True)
        return {
            "active": active,
            "recent": recent,
            "stats": stats,
            "totals": totals,
            "engine": "tobi-core-fallback",
        }

    def add_sample(self, machine_id: str, sample: dict) -> list[dict]:
        with self._lock:
            history = self._samples.setdefault(machine_id, deque(maxlen=MAX_SAMPLES))
            history.append(dict(sample))
            return [dict(item) for item in history]

    def samples(self, machine_id: str, limit: int = MAX_SAMPLES) -> list[dict]:
        with self._lock:
            history = list(self._samples.get(machine_id, ()))
        return [dict(item) for item in history[-max(1, limit) :]]

    def latest_samples(self) -> dict[str, dict]:
        with self._lock:
            return {
                machine_id: dict(history[-1])
                for machine_id, history in self._samples.items()
                if history
            }


telemetry = Telemetry()
