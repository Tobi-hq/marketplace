"""Isolated Node.js subprocess supervisor and Tobi Declarative UI translator.

Security invariants:
  * Never bundles a Node binary; discovers user-configured ``node_executable``
    or PATH ``node`` on demand.
  * Spawns the worker with a strictly scrubbed environment (no host LLM keys,
    no ``GITHUB_TOKEN``, no cloud credentials).
  * Uses ``CREATE_NO_WINDOW`` on Windows to prevent console window flashes.
  * Enforces SHA-256 trust pinning before loading external bundles when enabled.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from tobi_plugin_sdk import PluginUiTree

from .manifest import DshAuditReport, DshBundleSpec, audit_dsh_source, resolve_dsh_source
from .registry import DshBundleRegistry
from .theme_import import has_installed_dsh_themes, install_dsh_themes_to_user_dir
from .updater import check_all_bundle_updates, extract_npm_package_name

_WORKER_SCRIPT = Path(__file__).resolve().parent / "runtime" / "dsh_worker.mjs"

# Minimal safe OS environment variables forwarded to the isolated Node worker.
from .env_utils import (
    _extract_installed_pkg_dir,
    _slugify_package_spec,
    build_scrubbed_worker_env,
    default_bundles_dir,
    resolve_node_binary,
    resolve_npm_binary,
)
from .ui_declarative import build_bridge_panel_tree, translate_dsh_view_to_ui_node

class DshBridgeManager:
    """Manages the isolated Node.js Cordis worker, persistent registry, and loaded plugins."""

    def __init__(self, *, bundles_dir: Path | None = None) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._req_id = 0
        self._bundles_dir = (bundles_dir or default_bundles_dir()).expanduser().resolve()
        self._registry = DshBundleRegistry(self._bundles_dir)
        self._trusted_pins: dict[str, str] = {
            str(r["source_path"]): str(r["pinned_sha256"])
            for r in self._registry.all_records()
            if r.get("trusted") and r.get("pinned_sha256")
        }
        self._loaded_specs: dict[str, DshBundleSpec] = {}  # plugin_id -> spec
        self._node_version: str | None = None
        self._node_path: str | None = None
        self._restored_once = False
        self._restore_lock = asyncio.Lock()
        self._install_jobs: dict[str, dict[str, Any]] = {}
        self._proxy_blobs: dict[str, str] = {}
        self._bridge_deepseek_api_key: str | None = None

    def set_bridge_deepseek_api_key(self, key: str | None) -> None:
        cleaned = str(key).strip() if key else None
        self._bridge_deepseek_api_key = cleaned or None

    @property
    def trusted_pins(self) -> dict[str, str]:
        return dict(self._trusted_pins)

    @property
    def registry(self) -> DshBundleRegistry:
        return self._registry

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def trust_source(self, source_path: str | Path, *, pinned_abi: str = "1") -> DshBundleSpec:
        """Compute and pin the SHA-256 digest of a dsh bundle or plugin module."""
        spec = resolve_dsh_source(source_path, pinned_abi=pinned_abi)
        self._trusted_pins[spec.source_path] = spec.sha256
        self._registry.upsert(spec, trusted=True)
        return spec

    def audit_source(self, source_path: str | Path, *, pinned_abi: str = "1") -> DshAuditReport:
        return audit_dsh_source(source_path, pinned_abi=pinned_abi)

    async def install_npm_package(
        self,
        package_spec: str,
        *,
        pinned_abi: str = "1",
        node_executable: str = "",
        registry: str = "",
        bundles_dir: Path | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Install an npm dsh package into an isolated directory with ``--ignore-scripts``."""
        spec = package_spec.strip()
        if not spec:
            raise ValueError("package_spec is required")

        npm_bin = resolve_npm_binary(node_executable)
        if not npm_bin:
            raise RuntimeError(
                "npm binary not found. Install Node.js >= 20 or set "
                "'node_executable' in the dsh-compat plugin settings page."
            )

        root = (bundles_dir or default_bundles_dir()).expanduser().resolve()
        install_dir = root / _slugify_package_spec(spec)
        install_dir.mkdir(parents=True, exist_ok=True)

        pkg_json = install_dir / "package.json"
        if not pkg_json.is_file():
            pkg_json.write_text(
                json.dumps({"name": "tobi-dsh-bundle-env", "private": True, "version": "1.0.0"}),
                encoding="utf-8",
            )

        node_bin = resolve_node_binary(node_executable)
        extra_dir = str(Path(node_bin).parent) if node_bin else str(Path(npm_bin).parent)
        env = build_scrubbed_worker_env(extra_path_dir=extra_dir)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

        cmd_args = [
            npm_bin,
            "install",
            "--no-audit",
            "--no-fund",
            "--omit=dev",
            "--ignore-scripts",
            "--legacy-peer-deps",
        ]
        reg = registry.strip()
        if reg and reg.startswith("https://"):
            cmd_args.extend(["--registry", reg])
        cmd_args.append(spec)

        proc = await asyncio.create_subprocess_exec(
            *cmd_args,
            cwd=str(install_dir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            creationflags=creationflags,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"npm install timed out after {timeout:.0f}s for '{spec}'") from exc

        if proc.returncode != 0:
            err_txt = (stderr_b or stdout_b).decode("utf-8", errors="ignore").strip()
            raise RuntimeError(f"npm install failed ({proc.returncode}): {err_txt[:600]}")

        installed_pkg = _extract_installed_pkg_dir(install_dir)
        spec_obj = resolve_dsh_source(installed_pkg, pinned_abi=pinned_abi)
        report = self.audit_source(installed_pkg, pinned_abi=pinned_abi)
        install_cmd = " ".join(cmd_args)
        record = self._registry.upsert(
            spec_obj,
            package_spec=spec,
            install_dir=str(install_dir),
            install_cmd=install_cmd,
            registry_url=reg or "https://registry.npmjs.org",
            audit=report.model_dump(),
        )
        return {
            "ok": True,
            "package_spec": spec,
            "install_dir": str(install_dir),
            "install_cmd": install_cmd,
            "package_path": str(installed_pkg),
            "ignore_scripts": True,
            "audit": report.model_dump(),
            "record": record,
        }

    def start_install_job(
        self,
        package_spec: str,
        *,
        pinned_abi: str = "1",
        node_executable: str = "",
        registry: str = "",
        bundles_dir: Path | None = None,
        timeout: float = 240.0,
    ) -> dict[str, Any]:
        """Start a non-blocking npm install job with live log streaming."""
        spec = package_spec.strip()
        if not spec:
            raise ValueError("package_spec is required")
        npm_bin = resolve_npm_binary(node_executable)
        if not npm_bin:
            raise RuntimeError(
                "npm binary not found. Install Node.js >= 20 or set "
                "'node_executable' in the dsh-compat plugin settings page."
            )

        job_id = uuid.uuid4().hex[:12]
        job: dict[str, Any] = {
            "job_id": job_id,
            "package_spec": spec,
            "status": "running",
            "started_at": time.monotonic(),
            "finished_at": None,
            "logs": [f"$ npm install --ignore-scripts --legacy-peer-deps {spec}"],
            "result": None,
            "error": None,
        }
        # Keep only the 16 most recent jobs in memory
        if len(self._install_jobs) >= 16:
            oldest = next(iter(self._install_jobs))
            self._install_jobs.pop(oldest, None)
        self._install_jobs[job_id] = job

        async def _runner() -> None:
            def _append_log(line: str) -> None:
                text_line = line.rstrip("\r\n")
                if not text_line:
                    return
                logs: list[str] = job["logs"]
                logs.append(text_line[:400])
                if len(logs) > 200:
                    del logs[: len(logs) - 200]

            try:
                root = (bundles_dir or self._bundles_dir or default_bundles_dir()).expanduser().resolve()
                install_dir = root / _slugify_package_spec(spec)
                install_dir.mkdir(parents=True, exist_ok=True)
                pkg_json = install_dir / "package.json"
                if not pkg_json.is_file():
                    pkg_json.write_text(
                        json.dumps({"name": "tobi-dsh-bundle-env", "private": True, "version": "1.0.0"}),
                        encoding="utf-8",
                    )

                node_bin = resolve_node_binary(node_executable)
                extra_dir = str(Path(node_bin).parent) if node_bin else str(Path(npm_bin).parent)
                env = build_scrubbed_worker_env(extra_path_dir=extra_dir)
                creationflags = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
                )

                cmd_args = [
                    npm_bin,
                    "install",
                    "--loglevel=http",
                    "--no-audit",
                    "--no-fund",
                    "--omit=dev",
                    "--ignore-scripts",
                    "--legacy-peer-deps",
                    "--fetch-retries=1",
                    "--fetch-retry-mintimeout=1500",
                    "--fetch-retry-maxtimeout=5000",
                    "--fetch-timeout=20000",
                ]
                reg = registry.strip()
                if reg and reg.startswith("https://"):
                    cmd_args.extend(["--registry", reg])
                    env["npm_config_registry"] = reg
                # Isolate from stale host ~/.npmrc (e.g. defunct r.cnpmjs.org mirrors)
                empty_npmrc = install_dir / ".tobi-npmrc"
                if not empty_npmrc.exists():
                    empty_npmrc.write_text("", encoding="utf-8")
                env["npm_config_userconfig"] = str(empty_npmrc)
                cmd_args.append(spec)

                _append_log(f"[tobi] target dir: {install_dir}")
                proc = await asyncio.create_subprocess_exec(
                    *cmd_args,
                    cwd=str(install_dir),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=env,
                    creationflags=creationflags,
                )
                job["_proc"] = proc

                async def _drain() -> None:
                    assert proc.stdout is not None
                    while True:
                        raw_line = await proc.stdout.readline()
                        if not raw_line:
                            break
                        _append_log(raw_line.decode("utf-8", errors="ignore"))

                try:
                    await asyncio.wait_for(asyncio.gather(_drain(), proc.wait()), timeout=timeout)
                except TimeoutError as exc:
                    proc.kill()
                    await proc.wait()
                    raise RuntimeError(f"npm install timed out after {timeout:.0f}s for '{spec}'") from exc

                if proc.returncode != 0:
                    tail = "\n".join(job["logs"][-12:])
                    raise RuntimeError(f"npm install failed ({proc.returncode}):\n{tail}")

                _append_log("[tobi] resolving manifest & running static security audit...")
                installed_pkg = _extract_installed_pkg_dir(install_dir)
                spec_obj = resolve_dsh_source(installed_pkg, pinned_abi=pinned_abi)
                report = self.audit_source(installed_pkg, pinned_abi=pinned_abi)
                install_cmd = " ".join(cmd_args)
                record = self._registry.upsert(
                    spec_obj,
                    package_spec=spec,
                    install_dir=str(install_dir),
                    install_cmd=install_cmd,
                    registry_url=reg or "https://registry.npmjs.org",
                    audit=report.model_dump(),
                )
                _append_log(
                    f"[tobi] ready: {record.get('name', spec)}@{record.get('version', '0.0.0')} "
                    f"(sha256={report.sha256[:12]}...)"
                )
                job["result"] = {
                    "ok": True,
                    "package_spec": spec,
                    "install_dir": str(install_dir),
                    "install_cmd": install_cmd,
                    "package_path": str(installed_pkg),
                    "ignore_scripts": True,
                    "audit": report.model_dump(),
                    "record": record,
                }
                job["status"] = "done"
            except asyncio.CancelledError:
                _append_log("[tobi] 安装已取消")
                job["error"] = "安装已取消"
                job["status"] = "cancelled"
            except Exception as exc:
                if job.get("status") != "cancelled":
                    _append_log(f"[error] {exc}")
                    job["error"] = str(exc)
                    job["status"] = "error"
            finally:
                job.pop("_proc", None)
                job["finished_at"] = time.monotonic()

        job["_task"] = asyncio.create_task(_runner())
        return self.get_install_job(job_id)

    async def check_updates(self, *, registry: str = "", timeout: float = 8.0) -> list[dict[str, Any]]:
        """Concurrently check npm latest versions for all installed bundles."""
        records = self._registry.all_records()
        return await check_all_bundle_updates(records, registry_override=registry, timeout=timeout)

    def start_update_job(
        self,
        source_path: str,
        *,
        pinned_abi: str = "1",
        node_executable: str = "",
        registry: str = "",
        allowlisted_env_keys: tuple[str, ...] = (),
        explicit_secret: str | None = None,
        timeout: float = 240.0,
    ) -> dict[str, Any]:
        """Update an already-installed npm dsh bundle in-place, preserving config & Tobi themes."""
        rec = self._registry.get(source_path)
        if not rec:
            raise KeyError(f"Bundle not found: {source_path}")
        pkg_name = extract_npm_package_name(rec)
        if not pkg_name:
            raise ValueError("该插件为本地路径安装，不支持从 npm 自动更新")

        npm_bin = resolve_npm_binary(node_executable)
        if not npm_bin:
            raise RuntimeError("npm executable not found alongside Node.js or on PATH.")

        old_version = str(rec.get("version") or "0.0.0")
        old_enabled = bool(rec.get("enabled", False))
        old_trusted = bool(rec.get("trusted", False))
        reg = (registry or str(rec.get("registry_url") or "") or "https://registry.npmmirror.com").strip()
        install_dir = Path(
            str(rec.get("install_dir") or (self._bundles_dir / _slugify_package_spec(pkg_name)))
        ).expanduser().resolve()
        spec_latest = f"{pkg_name}@latest"
        had_tobi_theme = has_installed_dsh_themes(source_path)

        job_id = uuid.uuid4().hex[:10]
        now = time.monotonic()
        job: dict[str, Any] = {
            "job_id": job_id,
            "package_spec": spec_latest,
            "status": "running",
            "started_at": now,
            "finished_at": None,
            "logs": [f"$ npm install --ignore-scripts --legacy-peer-deps {spec_latest}"],
            "result": None,
            "error": None,
        }
        if len(self._install_jobs) >= 16:
            oldest = next(iter(self._install_jobs))
            self._install_jobs.pop(oldest, None)
        self._install_jobs[job_id] = job

        async def _runner() -> None:
            def _append_log(line: str) -> None:
                text_line = line.rstrip("\r\n")
                if not text_line:
                    return
                logs: list[str] = job["logs"]
                logs.append(text_line[:400])
                if len(logs) > 200:
                    del logs[: len(logs) - 200]

            try:
                # 1. Unload any currently running components of this bundle
                norm_src = str(Path(source_path).expanduser().resolve())
                to_unload = [
                    pid
                    for pid, sp in list(self._loaded_specs.items())
                    if sp.source_path == norm_src
                ]
                for pid in to_unload:
                    try:
                        await self.unload_plugin(pid, timeout=10.0)
                    except Exception:
                        pass
                if to_unload:
                    _append_log(f"[tobi] 已停止旧版运行组件 ({len(to_unload)} 个)")

                install_dir.mkdir(parents=True, exist_ok=True)
                pkg_json = install_dir / "package.json"
                if not pkg_json.is_file():
                    pkg_json.write_text(
                        json.dumps({"name": "tobi-dsh-bundle-env", "private": True, "version": "1.0.0"}),
                        encoding="utf-8",
                    )

                node_bin = resolve_node_binary(node_executable)
                extra_dir = str(Path(node_bin).parent) if node_bin else str(Path(npm_bin).parent)
                env = build_scrubbed_worker_env(extra_path_dir=extra_dir)
                creationflags = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
                )

                cmd_args = [
                    npm_bin,
                    "install",
                    "--loglevel=http",
                    "--no-audit",
                    "--no-fund",
                    "--omit=dev",
                    "--ignore-scripts",
                    "--legacy-peer-deps",
                    "--fetch-retries=1",
                    "--fetch-retry-mintimeout=1500",
                    "--fetch-retry-maxtimeout=5000",
                    "--fetch-timeout=20000",
                ]
                if reg and reg.startswith("https://"):
                    cmd_args.extend(["--registry", reg])
                    env["npm_config_registry"] = reg
                empty_npmrc = install_dir / ".tobi-npmrc"
                if not empty_npmrc.exists():
                    empty_npmrc.write_text("", encoding="utf-8")
                env["npm_config_userconfig"] = str(empty_npmrc)
                cmd_args.append(spec_latest)

                _append_log(f"[tobi] updating {pkg_name} ({old_version} -> latest) in {install_dir}")
                proc = await asyncio.create_subprocess_exec(
                    *cmd_args,
                    cwd=str(install_dir),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=env,
                    creationflags=creationflags,
                )
                job["_proc"] = proc

                async def _drain() -> None:
                    assert proc.stdout is not None
                    while True:
                        raw_line = await proc.stdout.readline()
                        if not raw_line:
                            break
                        _append_log(raw_line.decode("utf-8", errors="ignore"))

                try:
                    await asyncio.wait_for(asyncio.gather(_drain(), proc.wait()), timeout=timeout)
                except TimeoutError as exc:
                    proc.kill()
                    await proc.wait()
                    raise RuntimeError(f"npm update timed out after {timeout:.0f}s for '{pkg_name}'") from exc

                if proc.returncode != 0:
                    tail = "\n".join(job["logs"][-12:])
                    raise RuntimeError(f"npm update failed ({proc.returncode}):\n{tail}")

                _append_log("[tobi] 重新解析清单与静态安全审计...")
                installed_pkg = _extract_installed_pkg_dir(install_dir)
                spec_obj = resolve_dsh_source(installed_pkg, pinned_abi=pinned_abi)
                report = self.audit_source(installed_pkg, pinned_abi=pinned_abi)
                install_cmd = " ".join(cmd_args)
                record = self._registry.upsert(
                    spec_obj,
                    package_spec=pkg_name,
                    install_dir=str(install_dir),
                    install_cmd=install_cmd,
                    registry_url=reg or "https://registry.npmjs.org",
                    audit=report.model_dump(),
                    trusted=old_trusted,
                    enabled=old_enabled,
                )
                if old_trusted:
                    self._trusted_pins[spec_obj.source_path] = spec_obj.sha256

                reloaded = False
                if old_enabled and old_trusted:
                    _append_log("[tobi] 正在热重载新版组件（保留原组件配置）...")
                    try:
                        await self.load_bundle(
                            spec_obj.source_path,
                            pinned_abi=pinned_abi,
                            require_trust_pin=True,
                            node_executable=node_executable,
                            allowlisted_env_keys=allowlisted_env_keys,
                            explicit_secret=explicit_secret,
                            timeout=30.0,
                        )
                        reloaded = True
                    except Exception as reload_exc:
                        _append_log(f"[warn] 自动热重载失败（可手动开启）: {reload_exc}")

                theme_updated = False
                if had_tobi_theme:
                    try:
                        install_dsh_themes_to_user_dir(installed_pkg, preserve_user_edits=True)
                        theme_updated = True
                        _append_log("[tobi] 已原地更新 Tobi 外观主题（保留自定义名称、壁纸与字体设置）")
                    except Exception as theme_exc:
                        _append_log(f"[warn] 主题原地同步跳过: {theme_exc}")

                new_version = str(record.get("version") or "0.0.0")
                _append_log(f"[tobi] 更新完成: {pkg_name} {old_version} -> {new_version}")
                job["result"] = {
                    "ok": True,
                    "package_spec": pkg_name,
                    "old_version": old_version,
                    "new_version": new_version,
                    "reloaded": reloaded,
                    "theme_updated": theme_updated,
                    "package_path": str(installed_pkg),
                    "install_cmd": install_cmd,
                    "audit": report.model_dump(),
                    "record": record,
                }
                job["status"] = "done"
            except asyncio.CancelledError:
                _append_log("[tobi] 更新已取消")
                job["error"] = "更新已取消"
                job["status"] = "cancelled"
            except Exception as exc:
                if job.get("status") != "cancelled":
                    _append_log(f"[error] {exc}")
                    job["error"] = str(exc)
                    job["status"] = "error"
            finally:
                job.pop("_proc", None)
                job["finished_at"] = time.monotonic()

        job["_task"] = asyncio.create_task(_runner())
        return self.get_install_job(job_id)

    def cancel_install_job(self, job_id: str) -> dict[str, Any]:
        job = self._install_jobs.get(job_id)
        if not job:
            return {"ok": True, "job_id": job_id, "status": "not_found"}
        if job.get("status") == "running":
            job["status"] = "cancelled"
            job["error"] = "安装已取消"
            proc = job.get("_proc")
            if proc is not None and getattr(proc, "returncode", None) is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            task = job.get("_task")
            if task is not None and not task.done():
                task.cancel()
        return self.get_install_job(job_id)

    def get_install_job(self, job_id: str) -> dict[str, Any]:
        job = self._install_jobs.get(job_id)
        if not job:
            raise KeyError(f"Install job not found: {job_id}")
        end = job["finished_at"] or time.monotonic()
        return {
            "ok": True,
            "job_id": job["job_id"],
            "package_spec": job["package_spec"],
            "status": job["status"],
            "elapsed_s": round(max(0.0, end - job["started_at"]), 1),
            "logs": list(job["logs"][-120:]),
            "result": job["result"],
            "error": job["error"],
        }

    async def ensure_worker(
        self,
        *,
        node_executable: str = "",
        allowlisted_env_keys: tuple[str, ...] = (),
        explicit_secret: str | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Start the isolated Node.js worker if not already running and verify with ping."""
        if self.is_running:
            return {
                "ok": True,
                "node_path": self._node_path,
                "node_version": self._node_version,
            }

        node_bin = resolve_node_binary(node_executable)
        if not node_bin:
            raise RuntimeError(
                "Node.js runtime not found. Install Node.js >= 20 or set "
                "'node_executable' in the dsh-compat plugin settings page."
            )

        env = build_scrubbed_worker_env(
            allowlisted_keys=allowlisted_env_keys,
            explicit_secret=explicit_secret,
            extra_path_dir=str(Path(node_bin).parent),
            bridge_deepseek_api_key=self._bridge_deepseek_api_key,
        )

        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        self._proc = await asyncio.create_subprocess_exec(
            node_bin,
            str(_WORKER_SCRIPT),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            creationflags=creationflags,
            limit=4 * 1024 * 1024,
        )
        self._node_path = node_bin
        pong = await self._rpc("ping", {}, timeout=timeout)
        self._node_version = str(pong.get("node_version") or "")
        return {
            "ok": True,
            "node_path": self._node_path,
            "node_version": self._node_version,
            "dsh_abi": pong.get("dsh_abi", "1"),
        }

    async def _rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        async with self._lock:
            if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
                raise RuntimeError("dsh bridge worker is not running")
            if self._proc.returncode is not None:
                raise RuntimeError(
                    f"dsh bridge worker exited unexpectedly ({self._proc.returncode})"
                )

            self._req_id += 1
            req_id = self._req_id
            payload = json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            )
            self._proc.stdin.write((payload + "\n").encode("utf-8"))
            await self._proc.stdin.drain()

            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"dsh worker timed out waiting for '{method}' (id={req_id})")
                raw_line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=remaining)
                if not raw_line:
                    stderr_hint = ""
                    if self._proc.stderr is not None:
                        try:
                            err_bytes = await asyncio.wait_for(
                                self._proc.stderr.read(2048), timeout=0.5
                            )
                            stderr_hint = err_bytes.decode("utf-8", errors="ignore").strip()
                        except TimeoutError:
                            pass
                    raise RuntimeError(
                        f"dsh bridge worker closed stdout during '{method}'"
                        + (f": {stderr_hint}" if stderr_hint else "")
                    )
                text_line = raw_line.decode("utf-8", errors="ignore").strip()
                if not text_line:
                    continue
                try:
                    resp = json.loads(text_line)
                except json.JSONDecodeError:
                    # Skip stray non-JSON stdout lines emitted by bridged plugins
                    continue
                if not isinstance(resp, dict):
                    continue
                resp_id = resp.get("id")
                if resp_id != req_id:
                    # Discard stale/delayed responses from earlier timed-out RPCs
                    continue
                if "error" in resp and resp["error"]:
                    err = resp["error"]
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                    raise RuntimeError(f"dsh worker error ({method}): {msg}")
                result = resp.get("result")
                return result if isinstance(result, dict) else {"value": result}

    async def load_bundle(
        self,
        source_path: str | Path,
        *,
        pinned_abi: str = "1",
        require_trust_pin: bool = True,
        node_executable: str = "",
        allowlisted_env_keys: tuple[str, ...] = (),
        explicit_secret: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Verify SHA-256 trust pin (if required) and load all entries into the worker."""
        spec = resolve_dsh_source(source_path, pinned_abi=pinned_abi)
        if require_trust_pin:
            pinned = self._trusted_pins.get(spec.source_path)
            if pinned is None:
                raise PermissionError(
                    f"Untrusted dsh bundle '{spec.source_path}' (sha256={spec.sha256[:12]}…). "
                    f"Run `/dsh trust {spec.source_path}` first to pin its SHA-256 digest."
                )
            if pinned != spec.sha256:
                raise PermissionError(
                    f"SHA-256 mismatch for '{spec.source_path}'! "
                    f"Pinned={pinned[:12]}… Actual={spec.sha256[:12]}…. "
                    "Re-audit and run `/dsh trust` if the change is intentional."
                )

        await self.ensure_worker(
            node_executable=node_executable,
            allowlisted_env_keys=allowlisted_env_keys,
            explicit_secret=explicit_secret,
            timeout=timeout,
        )

        loaded: list[dict[str, Any]] = []
        reg_record = self._registry.upsert(spec, enabled=True)
        saved_comps = (
            reg_record.get("components") if isinstance(reg_record.get("components"), dict) else {}
        )
        for ent in spec.entries:
            comp_state = saved_comps.get(ent.plugin_id) or {}
            if comp_state and comp_state.get("enabled") is False:
                continue
            merged_cfg = dict(ent.config)
            if isinstance(comp_state.get("config"), dict):
                merged_cfg.update(comp_state["config"])
            summary = await self._rpc(
                "load",
                {
                    "plugin_id": ent.plugin_id,
                    "entry_path": ent.entry_path,
                    "config": merged_cfg,
                    "sha256": spec.sha256,
                },
                timeout=timeout,
            )
            self._loaded_specs[ent.plugin_id] = spec
            loaded.append(summary)

        return {
            "ok": True,
            "bundle": spec.model_dump(),
            "loaded": loaded,
        }

    async def restore_enabled_bundles(
        self,
        *,
        pinned_abi: str = "1",
        require_trust_pin: bool = True,
        node_executable: str = "",
        allowlisted_env_keys: tuple[str, ...] = (),
        explicit_secret: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        """Auto-restore previously enabled trusted bundles once after a host/worker restart."""
        async with self._restore_lock:
            if self._restored_once and self.is_running:
                return
            self._restored_once = True
            for rec in self._registry.all_records():
                if not rec.get("enabled") or not rec.get("trusted"):
                    continue
                comps = rec.get("components") if isinstance(rec.get("components"), dict) else {}
                if comps and not any(bool(c.get("enabled", True)) for c in comps.values()):
                    continue
                src = str(rec.get("source_path") or "")
                if not src or not Path(src).exists():
                    continue
                try:
                    await self.load_bundle(
                        src,
                        pinned_abi=pinned_abi,
                        require_trust_pin=require_trust_pin,
                        node_executable=node_executable,
                        allowlisted_env_keys=allowlisted_env_keys,
                        explicit_secret=explicit_secret,
                        timeout=timeout,
                    )
                except Exception:
                    # Never fail status/list on a stale or tampered persisted bundle.
                    continue

    async def get_registry_state(
        self,
        *,
        include_readme: bool = False,
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        """Return persisted bundles merged with live worker runtime status per component."""
        live_list = await self.list_plugins(timeout=timeout)
        live_by_id = {str(p.get("plugin_id")): p for p in live_list}
        out: list[dict[str, Any]] = []
        for rec in self._registry.all_records():
            comps_map = rec.get("components") if isinstance(rec.get("components"), dict) else {}
            components_out: list[dict[str, Any]] = []
            running_count = 0
            for pid, cdata in comps_map.items():
                live = live_by_id.get(pid)
                is_running = live is not None
                if is_running:
                    running_count += 1
                compact_tools = [
                    {
                        "name": str(t.get("name") or ""),
                        "description": str(t.get("description") or "")[:140],
                    }
                    for t in (live.get("tools", []) if live else [])
                ]
                components_out.append(
                    {
                        "plugin_id": pid,
                        "entry_path": str(cdata.get("entry_path") or ""),
                        "enabled": bool(cdata.get("enabled", True)),
                        "running": is_running,
                        "tools": compact_tools,
                        "commands": live.get("commands", []) if live else [],
                        "config": live.get("config", cdata.get("config", {}))
                        if live
                        else cdata.get("config", {}),
                        "config_schema": live.get("config_schema", {}) if live else {},
                    }
                )
            merged = dict(rec)
            if not include_readme:
                merged.pop("readme_markdown", None)
                merged.pop("audit", None)
            merged["description"] = str(merged.get("description") or "")[:240]
            merged["components"] = components_out
            merged["running_count"] = running_count
            merged["total_tools"] = sum(len(c["tools"]) for c in components_out)
            out.append(merged)
        return out

    def get_bundle_readme(self, source_path: str) -> str:
        rec = self._registry.get(source_path)
        if not rec:
            return ""
        return str(rec.get("readme_markdown") or "")

    async def set_bundle_enabled(
        self,
        source_path: str,
        enabled: bool,
        *,
        pinned_abi: str = "1",
        require_trust_pin: bool = True,
        node_executable: str = "",
        allowlisted_env_keys: tuple[str, ...] = (),
        explicit_secret: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        rec = self._registry.get(source_path)
        if not rec:
            raise FileNotFoundError(f"Bundle not found in registry: {source_path}")
        if enabled:
            return await self.load_bundle(
                rec["source_path"],
                pinned_abi=pinned_abi,
                require_trust_pin=require_trust_pin,
                node_executable=node_executable,
                allowlisted_env_keys=allowlisted_env_keys,
                explicit_secret=explicit_secret,
                timeout=timeout,
            )
        comps = rec.get("components") if isinstance(rec.get("components"), dict) else {}
        for pid in list(comps.keys()):
            await self.unload_plugin(pid, timeout=timeout)
        self._registry.set_enabled(rec["source_path"], False)
        return {"ok": True, "enabled": False, "source_path": rec["source_path"]}

    async def set_component_enabled(
        self,
        source_path: str,
        plugin_id: str,
        enabled: bool,
        *,
        pinned_abi: str = "1",
        require_trust_pin: bool = True,
        node_executable: str = "",
        allowlisted_env_keys: tuple[str, ...] = (),
        explicit_secret: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        rec = self._registry.set_component(source_path, plugin_id, enabled=enabled)
        if not rec:
            raise FileNotFoundError(f"Component '{plugin_id}' not found in {source_path}")
        if not enabled:
            await self.unload_plugin(plugin_id, timeout=timeout)
            comps = rec.get("components") if isinstance(rec.get("components"), dict) else {}
            if comps and not any(bool(c.get("enabled", True)) for c in comps.values()):
                self._registry.set_enabled(rec["source_path"], False)
            return {"ok": True, "plugin_id": plugin_id, "enabled": False}
        spec = resolve_dsh_source(rec["source_path"], pinned_abi=pinned_abi)
        if require_trust_pin and self._trusted_pins.get(spec.source_path) != spec.sha256:
            raise PermissionError("Bundle SHA-256 is not trusted or changed; trust it first.")
        await self.ensure_worker(
            node_executable=node_executable,
            allowlisted_env_keys=allowlisted_env_keys,
            explicit_secret=explicit_secret,
            timeout=timeout,
        )
        comp = (rec.get("components") or {}).get(plugin_id) or {}
        summary = await self._rpc(
            "load",
            {
                "plugin_id": plugin_id,
                "entry_path": str(comp.get("entry_path") or ""),
                "config": comp.get("config") or {},
                "sha256": spec.sha256,
            },
            timeout=timeout,
        )
        self._loaded_specs[plugin_id] = spec
        self._registry.set_enabled(rec["source_path"], True)
        return {"ok": True, "plugin_id": plugin_id, "enabled": True, "summary": summary}

    async def update_component_config(
        self,
        source_path: str,
        plugin_id: str,
        config: dict[str, Any],
        *,
        pinned_abi: str = "1",
        require_trust_pin: bool = True,
        node_executable: str = "",
        allowlisted_env_keys: tuple[str, ...] = (),
        explicit_secret: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        rec = self._registry.set_component(source_path, plugin_id, config=config)
        if not rec:
            raise FileNotFoundError(f"Component '{plugin_id}' not found in {source_path}")
        comp = (rec.get("components") or {}).get(plugin_id) or {}
        if rec.get("enabled") and comp.get("enabled", True):
            return await self.set_component_enabled(
                source_path,
                plugin_id,
                True,
                pinned_abi=pinned_abi,
                require_trust_pin=require_trust_pin,
                node_executable=node_executable,
                allowlisted_env_keys=allowlisted_env_keys,
                explicit_secret=explicit_secret,
                timeout=timeout,
            )
        return {"ok": True, "plugin_id": plugin_id, "config": config}

    async def remove_bundle(self, source_path: str, *, timeout: float = 15.0) -> dict[str, Any]:
        rec = self._registry.get(source_path)
        if rec:
            comps = rec.get("components") if isinstance(rec.get("components"), dict) else {}
            for pid in list(comps.keys()):
                await self.unload_plugin(pid, timeout=timeout)
            self._trusted_pins.pop(rec["source_path"], None)
        removed = self._registry.remove(source_path)
        return {"ok": True, "removed": removed, "source_path": source_path}

    async def unload_plugin(self, plugin_id: str, *, timeout: float = 15.0) -> dict[str, Any]:
        if not self.is_running:
            self._loaded_specs.pop(plugin_id, None)
            return {"unloaded": False, "plugin_id": plugin_id}
        res = await self._rpc("unload", {"plugin_id": plugin_id}, timeout=timeout)
        self._loaded_specs.pop(plugin_id, None)
        return res

    async def list_plugins(self, *, timeout: float = 15.0) -> list[dict[str, Any]]:
        if not self.is_running:
            return []
        res = await self._rpc("list", {}, timeout=timeout)
        plugins = res.get("plugins")
        return plugins if isinstance(plugins, list) else []

    async def invoke_tool(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
        *,
        plugin_id: str | None = None,
        session_id: str | None = None,
        cwd: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        if not self.is_running:
            raise RuntimeError("No dsh plugins loaded (worker not running)")
        payload: dict[str, Any] = {
            "tool_name": tool_name,
            "plugin_id": plugin_id,
            "args": args or {},
        }
        if session_id:
            payload["session_id"] = session_id
        if cwd:
            payload["cwd"] = cwd
        return await self._rpc("invoke_tool", payload, timeout=timeout)

    async def invoke_command(
        self,
        command_name: str,
        args: str = "",
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        if not self.is_running:
            raise RuntimeError("No dsh plugins loaded (worker not running)")
        return await self._rpc(
            "invoke_command",
            {"command_name": command_name, "args": args},
            timeout=timeout,
        )

    async def list_tap_index_assets(self, *, timeout: float = 10.0) -> list[dict[str, Any]]:
        """Return safe relative script/style paths captured from ``ctx.webServer.tapIndex``.

        Script assets are staged into ``ui_dist/staged/tap_*.js`` so the sandboxed
        overlay iframe can load them via ``<script src="staged/...">`` in strict
        compliance with Tobi's ``script-src http://127.0.0.1:<port>`` CSP (zero inline JS).
        """
        if not self.is_running:
            return []
        try:
            res = await self._rpc("list_tap_index_assets", {}, timeout=timeout)
            raw_assets = res.get("assets")
            if not isinstance(raw_assets, list):
                return []
        except Exception:
            return []

        staged_dir = Path(__file__).resolve().parents[2] / "ui_dist" / "staged"
        try:
            staged_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            staged_dir = None

        out: list[dict[str, Any]] = []
        active_tap_files: set[str] = set()
        for item in raw_assets:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "script")
            path = str(item.get("path") or "")
            plugin_id = str(item.get("plugin_id") or "")
            if not path.startswith("/") or path.startswith("//"):
                continue
            entry: dict[str, Any] = {
                "plugin_id": plugin_id,
                "kind": kind,
                "path": path,
                "staged_url": "",
            }
            if kind == "script" and staged_dir is not None:
                try:
                    proxy_res = await self._rpc(
                        "http_proxy",
                        {"method": "GET", "path": path, "headers": {}, "body": ""},
                        timeout=timeout,
                    )
                    if int(proxy_res.get("status") or 0) == 200:
                        raw_body = str(proxy_res.get("body") or "")
                        if proxy_res.get("is_base64"):
                            import base64

                            js_bytes = base64.b64decode(raw_body)
                        else:
                            js_bytes = raw_body.encode("utf-8")
                        if js_bytes:
                            digest = hashlib.sha256(js_bytes).hexdigest()
                            fname = f"tap_{_slugify_package_spec(plugin_id)}_{digest[:8]}.js"
                            dst = staged_dir / fname
                            if not dst.is_file() or dst.stat().st_size != len(js_bytes):
                                dst.write_bytes(js_bytes)
                            active_tap_files.add(fname)
                            entry["staged_url"] = f"staged/{fname}?v={digest[:10]}"
                except Exception:
                    pass
            out.append(entry)

        if staged_dir is not None:
            for existing in staged_dir.glob("tap_*.js"):
                if existing.name not in active_tap_files:
                    try:
                        existing.unlink()
                    except OSError:
                        pass
        return out

    async def render_views(self, *, timeout: float = 15.0) -> list[dict[str, Any]]:
        if not self.is_running:
            return []
        res = await self._rpc("render_views", {}, timeout=timeout)
        views = res.get("views")
        return views if isinstance(views, list) else []

    async def http_proxy(
        self,
        *,
        method: str = "GET",
        path: str = "/",
        headers: dict[str, str] | None = None,
        body: str = "",
        session_id: str | None = None,
        cwd: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Forward a virtual HTTP request to a plugin's in-memory ``ctx.webServer`` route."""
        if not self.is_running:
            return {
                "status": 503,
                "headers": {"content-type": "application/json"},
                "body": json.dumps({"ok": False, "error": "dsh bridge worker not running"}),
                "is_base64": False,
            }
        rpc_params: dict[str, Any] = {
            "method": method,
            "path": path,
            "headers": headers or {},
            "body": body,
        }
        if session_id:
            rpc_params["session_id"] = session_id
        if cwd:
            rpc_params["cwd"] = cwd
        res = await self._rpc("http_proxy", rpc_params, timeout=timeout)
        # Keep each JSON-RPC frame safely below 64KB StreamReader ceiling;
        # spill larger payloads (e.g. .webm/.png animations) into chunked retrieval.
        raw_body = str(res.get("body") or "")
        chunk_limit = 46_000
        if len(raw_body) > chunk_limit:
            blob_id = uuid.uuid4().hex[:12]
            if len(self._proxy_blobs) >= 64:
                oldest = next(iter(self._proxy_blobs))
                self._proxy_blobs.pop(oldest, None)
            self._proxy_blobs[blob_id] = raw_body
            res = dict(res)
            res["body"] = raw_body[:chunk_limit]
            res["blob_id"] = blob_id
            res["total_len"] = len(raw_body)
            res["chunk_len"] = chunk_limit
            res["next_offset"] = chunk_limit
        return res

    def read_http_proxy_chunk(
        self,
        blob_id: str,
        *,
        offset: int = 0,
        length: int = 46_000,
    ) -> dict[str, Any]:
        raw = self._proxy_blobs.get(str(blob_id or ""))
        if raw is None:
            raise KeyError(f"Proxy blob expired or not found: {blob_id}")
        safe_off = max(0, min(int(offset), len(raw)))
        safe_len = max(1, min(int(length), 46_000))
        chunk = raw[safe_off : safe_off + safe_len]
        next_off = safe_off + len(chunk)
        eof = next_off >= len(raw)
        return {
            "ok": True,
            "chunk": chunk,
            "next_offset": next_off,
            "total_len": len(raw),
            "eof": eof,
        }

    async def dispatch_lifecycle_event(
        self,
        event: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 4.0,
    ) -> dict[str, Any]:
        """Forward a sanitized Tobi lifecycle event into the isolated dsh worker."""
        if not self.is_running:
            return {"ok": True, "forwarded": False}
        try:
            return await self._rpc(
                "emit_event",
                {"event": str(event or ""), "payload": dict(payload or {})},
                timeout=timeout,
            )
        except Exception:
            return {"ok": False, "forwarded": False}

    async def list_web_routes(self, *, timeout: float = 10.0) -> list[dict[str, Any]]:
        if not self.is_running:
            return []
        res = await self._rpc("list_routes", {}, timeout=timeout)
        routes = res.get("routes")
        return routes if isinstance(routes, list) else []

    def _staged_client_dir(self) -> Path | None:
        candidates: list[Path] = [Path(__file__).resolve().parents[2] / "ui_dist"]
        plugins_root = Path.home() / ".tobi" / "plugins"
        if plugins_root.is_dir():
            for p in sorted(plugins_root.rglob("ui_dist"), reverse=True):
                if p.is_dir() and "dsh-compat" in str(p):
                    candidates.append(p)
        for ui_dist in candidates:
            if ui_dist.is_dir():
                staged = ui_dist / "staged"
                staged.mkdir(parents=True, exist_ok=True)
                return staged
        return None

    def list_client_entries(self) -> list[dict[str, Any]]:
        """Discover and stage ``./client`` WebView bundles for trusted, enabled dsh plugins."""
        staged_dir = self._staged_client_dir()
        entries: list[dict[str, Any]] = []
        active_staged_files: set[str] = set()

        for rec in self._registry.all_records():
            if not rec.get("enabled") or not rec.get("trusted"):
                continue
            comps = rec.get("components") if isinstance(rec.get("components"), dict) else {}
            if comps and not any(bool(c.get("enabled", True)) for c in comps.values()):
                continue
            src = Path(str(rec.get("source_path") or ""))
            pkg_dir = src if src.is_dir() else src.parent
            pkg_json = pkg_dir / "package.json"
            if not pkg_json.is_file():
                continue
            try:
                data = json.loads(pkg_json.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            exports = data.get("exports") if isinstance(data, dict) else None
            client_rel: str | None = None
            if isinstance(exports, dict) and "./client" in exports:
                node = exports["./client"]
                if isinstance(node, str):
                    client_rel = node
                elif isinstance(node, dict):
                    for k in ("default", "import", "browser"):
                        if isinstance(node.get(k), str):
                            client_rel = node[k]
                            break
            if not client_rel:
                continue
            client_file = (pkg_dir / client_rel).resolve()
            try:
                client_file.relative_to(pkg_dir.resolve())
            except ValueError:
                continue
            if not client_file.is_file():
                continue

            name = str(rec.get("name") or pkg_dir.name)
            sha = str(rec.get("sha256") or "")
            staged_url = ""
            if staged_dir is not None:
                fname = f"{_slugify_package_spec(name)}.js"
                dst = staged_dir / fname
                try:
                    shutil.copyfile(client_file, dst)
                    active_staged_files.add(fname)
                    staged_url = f"staged/{fname}?v={sha[:10] or '1'}"
                except OSError:
                    staged_url = ""

            entries.append(
                {
                    "name": name,
                    "source_path": str(rec.get("source_path") or ""),
                    "client_path": str(client_file),
                    "staged_url": staged_url,
                    "size_bytes": client_file.stat().st_size,
                    "sha256": sha,
                }
            )

        # Clean up staged scripts for disabled/removed plugins (preserve tap_*.js).
        if staged_dir is not None:
            for existing in staged_dir.glob("*.js"):
                if existing.name.startswith("tap_"):
                    continue
                if existing.name not in active_staged_files:
                    try:
                        existing.unlink()
                    except OSError:
                        pass

        return entries

    def read_client_chunk(
        self,
        source_path: str,
        *,
        offset: int = 0,
        length: int = 24_576,
    ) -> dict[str, Any]:
        """Read a bounded UTF-8 chunk of a trusted bundle's ``./client`` JS file."""
        allowed = {e["source_path"]: Path(e["client_path"]) for e in self.list_client_entries()}
        key = str(Path(source_path).expanduser().resolve())
        target = allowed.get(key)
        if target is None or not target.is_file():
            raise FileNotFoundError(f"Trusted client bundle not found for: {source_path}")
        raw = target.read_bytes()
        safe_offset = max(0, min(int(offset), len(raw)))
        safe_len = max(1, min(int(length), 24_576))
        slice_bytes = raw[safe_offset : safe_offset + safe_len]
        next_offset = safe_offset + len(slice_bytes)
        return {
            "ok": True,
            "offset": safe_offset,
            "next_offset": next_offset,
            "total_bytes": len(raw),
            "eof": next_offset >= len(raw),
            "chunk_b64": __import__("base64").b64encode(slice_bytes).decode("ascii"),
        }

    async def build_panel_tree(
        self,
        *,
        configured_node: str = "",
        pinned_abi: str = "1",
        require_trust_pin: bool = True,
        package_input: str = "",
        last_notice: str = "",
        last_notice_tone: str = "info",
        last_audit: dict[str, Any] | None = None,
    ) -> PluginUiTree:
        return await build_bridge_panel_tree(
            self,
            configured_node=configured_node,
            pinned_abi=pinned_abi,
            require_trust_pin=require_trust_pin,
            package_input=package_input,
            last_notice=last_notice,
            last_notice_tone=last_notice_tone,
            last_audit=last_audit,
        )

    async def shutdown(self) -> None:
        if self._proc is None:
            return
        if self._proc.returncode is None:
            try:
                await self._rpc("shutdown", {}, timeout=3.0)
            except Exception:
                try:
                    self._proc.terminate()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
            except TimeoutError:
                self._proc.kill()
        self._proc = None
        self._loaded_specs.clear()
