"""Per-package runner process lifecycle: ports, spawn, health, restart, drain.

Processes are keyed by ``(pkg_id, version)`` so a new version can start next to
the running one; the old version is drained after the harness has switched its
``base_url`` (driven by the install flow).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import socket
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from loguru import logger

from app.core.errors import ServiceError
from app.mcp.ext_client import McpExtClient, McpExtError
from zipkit import store
from zipkit.settings import ZipkitSettings

LOG_LIMIT = 200
BACKOFF_STEPS = (1, 2, 4, 8, 16, 32, 60)
MAX_START_FAILURES = 5


def derived_token(master: str, pkg_id: str) -> str:
    return hmac.new(master.encode("utf-8"), pkg_id.encode("utf-8"), hashlib.sha256).hexdigest()


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class ManagedProcess:
    pkg_id: str
    version: str
    port: int
    proc: Any | None = None
    extern_pid: int = 0
    started_at: str = ""
    stop_requested: bool = False
    start_failures: int = 0
    stderr_task: asyncio.Task[None] | None = None
    logs: deque = field(default_factory=lambda: deque(maxlen=LOG_LIMIT))
    # 原始 stderr 尾部：进程崩溃时用真实 traceback 回填任务错误，而不是只报连接失败。
    stderr_tail: deque = field(default_factory=lambda: deque(maxlen=40))

    @property
    def pid(self) -> int:
        if self.proc is not None:
            return int(getattr(self.proc, "pid", 0) or 0)
        return int(self.extern_pid or 0)

    @property
    def alive(self) -> bool:
        if self.proc is not None:
            return self.proc.returncode is None
        return _pid_alive(self.pid)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _runner_cmdline(pid: int) -> list[str]:
    try:
        raw = open(f"/proc/{pid}/cmdline", "rb").read()  # noqa: SIM115 - best effort snapshot
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\x00") if part]


class Supervisor:
    def __init__(self, settings: ZipkitSettings) -> None:
        self.settings = settings
        self._procs: dict[tuple[str, str], ManagedProcess] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._port_lock = asyncio.Lock()

    # ------------------------------------------------------------- helpers
    def _lock(self, pkg_id: str) -> asyncio.Lock:
        lock = self._locks.get(pkg_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[pkg_id] = lock
        return lock

    def base_url(self, pkg_id: str, port: int) -> str:
        return f"http://127.0.0.1:{port}/mcp/{pkg_id}"

    def get(self, pkg_id: str, version: str) -> ManagedProcess | None:
        managed = self._procs.get((pkg_id, version))
        return managed if managed is not None and managed.alive else None

    def running_pids(self) -> dict[str, int]:
        return {
            f"{pkg}@{version}": managed.pid
            for (pkg, version), managed in self._procs.items()
            if managed.alive
        }

    def running_count(self) -> int:
        return sum(1 for managed in self._procs.values() if managed.alive)

    def logs(self, pkg_id: str, limit: int = 200) -> list[dict[str, Any]]:
        merged: list[dict[str, Any]] = []
        for (pkg, _version), managed in self._procs.items():
            if pkg == pkg_id:
                merged.extend(managed.logs)
        return merged[-max(1, limit):]

    async def _alloc_port(self) -> int:
        used = {managed.port for managed in self._procs.values() if managed.alive}
        async with self._port_lock:
            for port in range(self.settings.port_min, self.settings.port_max + 1):
                if port in used:
                    continue
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:
                        sock.bind(("127.0.0.1", port))
                    except OSError:
                        continue
                return port
        raise ServiceError("zipkit 端口段已耗尽", 500)

    # -------------------------------------------------------- lifecycle
    async def start(self, pkg_id: str, version: str) -> dict[str, Any]:
        """Start (or reuse) the process for one version; never touches other versions."""
        async with self._lock(pkg_id):
            existing = self.get(pkg_id, version)
            if existing is not None:
                return self._state_for(pkg_id, version, existing.port)
            adopted = await self._adopt_from_state(pkg_id, version)
            if adopted is not None:
                return adopted
            if self.running_count() >= self.settings.max_running:
                raise ServiceError(
                    f"同时运行的工具包已达上限 {self.settings.max_running}", 429
                )
            return await self._spawn(pkg_id, version)

    async def _adopt_from_state(self, pkg_id: str, version: str) -> dict[str, Any] | None:
        """Adopt a runner left running by the previous zipkit process (blue-green swap)."""
        state = store.read_state(self.settings.root, pkg_id)
        if state.get("active_version") != version:
            return None
        port = int(state.get("port") or 0)
        pid = int(state.get("pid") or 0)
        if port <= 0 or pid <= 0:
            return None
        runner = str(store.version_dir(self.settings.root, pkg_id, version) / "runner.py")
        cmdline = _runner_cmdline(pid)
        if runner not in cmdline:
            return None
        try:
            idx = cmdline.index("--port")
            if idx + 1 >= len(cmdline) or cmdline[idx + 1] != str(port):
                return None
        except ValueError:
            return None
        managed = ManagedProcess(
            pkg_id=pkg_id,
            version=version,
            port=port,
            extern_pid=pid,
            started_at=str(state.get("started_at") or _now_iso()),
        )
        self._procs[(pkg_id, version)] = managed
        try:
            await self._await_healthy(pkg_id, version, port, managed, timeout=10.0)
        except Exception as exc:  # noqa: BLE001 - stale pid; fall back to fresh spawn
            logger.warning("[zipkit] adopt failed pkg={} pid={} err={}", pkg_id, pid, exc)
            self._procs.pop((pkg_id, version), None)
            await self._terminate_pid(pid)
            return None
        asyncio.create_task(self._watch_extern(managed))
        logger.info("[zipkit] adopted runner pkg={} version={} pid={} port={}", pkg_id, version, pid, port)
        return self._state_for(pkg_id, version, port)

    async def _spawn(self, pkg_id: str, version: str) -> dict[str, Any]:
        version_path = store.version_dir(self.settings.root, pkg_id, version)
        runner = version_path / "runner.py"
        python = version_path / "venv" / "bin" / "python"
        if not runner.is_file() or not python.is_file():
            raise ServiceError(f"版本目录缺少 runner 或 venv：{pkg_id}@{version}", 400)

        port = await self._alloc_port()
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "PYTHONUNBUFFERED": "1",
            "OH_ZIPKIT_PKG_TOKEN": derived_token(self.settings.token, pkg_id),
            "OH_ZIPKIT_ADMIN_URL": self.settings.admin_url,
        }
        proc = await asyncio.create_subprocess_exec(
            str(python),
            str(runner),
            "--pkg",
            pkg_id,
            "--version",
            version,
            "--port",
            str(port),
            "--admin-url",
            self.settings.admin_url,
            cwd=str(version_path),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        managed = ManagedProcess(
            pkg_id=pkg_id, version=version, port=port, proc=proc, started_at=_now_iso()
        )
        self._procs[(pkg_id, version)] = managed
        managed.stderr_task = asyncio.create_task(self._drain_stderr(managed))
        asyncio.create_task(self._watch(managed))

        try:
            await self._await_healthy(pkg_id, version, port, managed, timeout=60.0)
        except Exception:
            managed.stop_requested = True
            await self._kill(managed)
            self._procs.pop((pkg_id, version), None)
            raise
        return self._state_for(pkg_id, version, port)

    def _state_for(self, pkg_id: str, version: str, port: int) -> dict[str, Any]:
        state = store.read_state(self.settings.root, pkg_id)
        state.update(
            {
                "active_version": version,
                "port": port,
                "pid": self.get(pkg_id, version).pid if self.get(pkg_id, version) else 0,
                "started_at": _now_iso(),
                "status": "installed",
                "last_error": "",
            }
        )
        store.write_state(self.settings.root, pkg_id, state)
        return state

    async def _await_healthy(
        self,
        pkg_id: str,
        version: str,
        port: int,
        managed: ManagedProcess,
        *,
        timeout: float,
    ) -> list[dict[str, Any]]:
        url = self.base_url(pkg_id, port)
        deadline = time.monotonic() + timeout
        last_error = ""
        while time.monotonic() < deadline:
            if not managed.alive:
                await self._flush_stderr(managed)
                detail = self._stderr_summary(managed) or last_error
                raise ServiceError(f"工具包进程提前退出：{detail}", 400)
            try:
                async with McpExtClient(url, timeout=5.0) as client:
                    tools = await client.list_tools()
                if tools:
                    return tools
                last_error = "工具列表为空"
            except (McpExtError, OSError) as exc:
                last_error = str(exc)[:200]
            await asyncio.sleep(0.5)
        detail = self._stderr_summary(managed)
        if detail:
            raise ServiceError(f"工具包启动健康探测超时：{last_error}；{detail}", 400)
        raise ServiceError(f"工具包启动健康探测超时：{last_error}", 400)

    async def _flush_stderr(self, managed: ManagedProcess | None) -> None:
        """等 stderr 泵把已缓冲内容读完，避免读到半截 traceback。"""
        if managed is None or managed.stderr_task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(managed.stderr_task), timeout=1.0)
        except (TimeoutError, asyncio.CancelledError):
            pass

    def _stderr_summary(self, managed: ManagedProcess | None) -> str:
        """从 stderr 尾部提炼最有用的一行（优先 Exception 行），无则取末尾非空行。"""
        if managed is None or not managed.stderr_tail:
            return ""
        lines = [line for line in managed.stderr_tail if line.strip()]
        if not lines:
            return ""
        for line in reversed(lines):
            if "Error" in line or "Exception" in line or "SystemExit" in line:
                return line[:300]
        return lines[-1][:300]

    async def stop(self, pkg_id: str, *, drain_seconds: float = 30.0, version: str = "") -> None:
        async with self._lock(pkg_id):
            targets = [
                key for key in self._procs if key[0] == pkg_id and (not version or key[1] == version)
            ]
            for key in targets:
                await self._stop_one(key, drain_seconds=drain_seconds)

    async def stop_version(self, pkg_id: str, version: str, *, drain_seconds: float = 30.0) -> None:
        await self.stop(pkg_id, drain_seconds=drain_seconds, version=version)

    async def _stop_one(self, key: tuple[str, str], *, drain_seconds: float) -> None:
        managed = self._procs.pop(key, None)
        if managed is None:
            return
        managed.stop_requested = True
        proc = managed.proc
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=max(1.0, drain_seconds))
            except TimeoutError:
                await self._kill(managed)
        elif managed.extern_pid:
            await self._terminate_pid(managed.extern_pid, drain_seconds=drain_seconds)
        if managed.stderr_task is not None:
            managed.stderr_task.cancel()

    async def _terminate_pid(self, pid: int, *, drain_seconds: float = 5.0) -> None:
        if not _pid_alive(pid):
            return
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + max(1.0, drain_seconds)
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return
            await asyncio.sleep(0.2)
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            return
        for _ in range(25):
            if not _pid_alive(pid):
                return
            await asyncio.sleep(0.2)
        logger.warning("[zipkit] kill timeout pid={}", pid)

    async def restart(self, pkg_id: str) -> dict[str, Any]:
        state = store.read_state(self.settings.root, pkg_id)
        version = state.get("active_version") or ""
        if not version:
            raise ServiceError("该工具包尚未安装任何版本", 404)
        async with self._lock(pkg_id):
            await self._stop_one((pkg_id, version), drain_seconds=5.0)
            state = await self._spawn(pkg_id, version)
        state["enabled"] = True
        store.write_state(self.settings.root, pkg_id, state)
        return state

    async def _kill(self, managed: ManagedProcess) -> None:
        proc = managed.proc
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.kill()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except TimeoutError:
            logger.warning("[zipkit] kill timeout pkg={} pid={}", managed.pkg_id, managed.pid)

    # ---------------------------------------------------------- monitors
    async def _watch(self, managed: ManagedProcess) -> None:
        proc = managed.proc
        if proc is None:
            return
        exit_code = await proc.wait()
        if managed.stop_requested:
            return
        await self._handle_exit(managed, exit_code)

    async def _drain_stderr(self, managed: ManagedProcess) -> None:
        proc = managed.proc
        if proc is None or proc.stderr is None:
            return
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").strip()
            if not text:
                continue
            if text.startswith("OHLOG "):
                try:
                    entry = json.loads(text[len("OHLOG "):])
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("kind") == "tool":
                    managed.logs.append(
                        {
                            "ts": _now_iso(),
                            "tool": str(entry.get("tool") or ""),
                            "status": str(entry.get("status") or ""),
                            "duration_ms": int(entry.get("duration_ms") or 0),
                            "error": str(entry.get("error") or ""),
                        }
                    )
            else:
                managed.stderr_tail.append(text)
                logger.debug("[zipkit:{}] {}", managed.pkg_id, text[:300])

    async def _watch_extern(self, managed: ManagedProcess) -> None:
        """Poll an adopted runner until it exits, then reuse the self-heal path."""
        while not managed.stop_requested and _pid_alive(managed.pid):
            await asyncio.sleep(1.0)
        if managed.stop_requested or (managed.pkg_id, managed.version) not in self._procs:
            return
        exit_code = -1
        try:
            with open(f"/proc/{managed.pid}/stat", "rb") as handle:
                fields = handle.read().rsplit(b")", 1)[-1].split()
            if len(fields) > 49:
                raw_code = fields[49].decode("ascii", "ignore")
                exit_code = int(raw_code) if raw_code.lstrip("-").isdigit() else -1
        except OSError:
            pass
        await self._handle_exit(managed, exit_code)

    async def _handle_exit(self, managed: ManagedProcess, exit_code: int) -> None:
        key = (managed.pkg_id, managed.version)
        logger.warning("[zipkit] runner exited pkg={} version={} code={}", managed.pkg_id, managed.version, exit_code)
        state = store.read_state(self.settings.root, managed.pkg_id)
        state["last_error"] = f"进程退出（exit {exit_code}）"

        # 仅当这个版本仍是 active 且包处于启用态时才自愈重启。
        if not state.get("enabled", False) or state.get("active_version") != managed.version:
            self._procs.pop(key, None)
            store.write_state(self.settings.root, managed.pkg_id, state)
            return

        managed.start_failures += 1
        if managed.start_failures > MAX_START_FAILURES:
            state["status"] = "failed"
            state["pid"] = 0
            store.write_state(self.settings.root, managed.pkg_id, state)
            self._procs.pop(key, None)
            return
        backoff = BACKOFF_STEPS[min(managed.start_failures - 1, len(BACKOFF_STEPS) - 1)]
        state["status"] = "installing"
        state["pid"] = 0
        store.write_state(self.settings.root, managed.pkg_id, state)
        await asyncio.sleep(backoff)
        if managed.stop_requested:
            return
        try:
            async with self._lock(managed.pkg_id):
                self._procs.pop(key, None)
                await self._spawn(managed.pkg_id, managed.version)
            logger.info("[zipkit] runner restarted pkg={} version={}", managed.pkg_id, managed.version)
        except Exception as exc:  # noqa: BLE001 - retry budget keeps counting
            logger.warning("[zipkit] restart failed pkg={} err={}", managed.pkg_id, exc)
            state = store.read_state(self.settings.root, managed.pkg_id)
            state["status"] = "failed" if managed.start_failures >= MAX_START_FAILURES else "installing"
            state["last_error"] = str(exc)[:500]
            store.write_state(self.settings.root, managed.pkg_id, state)

    async def shutdown(self) -> None:
        for pkg_id in {key[0] for key in self._procs}:
            await self.stop(pkg_id, drain_seconds=5.0)

    def release_runners(self) -> None:
        """Forget managed runners without killing them.

        Used when the management plane stops for a blue-green handoff: runners
        keep serving and the next slot adopts them from state.json.
        """
        for key, managed in list(self._procs.items()):
            managed.stop_requested = True
            self._procs.pop(key, None)
            logger.info(
                "[zipkit] released runner pkg={} version={} pid={}",
                managed.pkg_id,
                managed.version,
                managed.pid,
            )