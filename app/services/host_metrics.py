"""Read-only host metrics used by the built-in monitoring MCP tools.

Security model: the model never supplies a command. Every command is a fixed
entry in :data:`FIXED_COMMANDS` and is launched with
``asyncio.create_subprocess_exec`` (argument list, no shell), so tool
arguments can never be interpreted as shell syntax. The only extra argument
accepted is a systemd unit name taken from the deployment allowlist
``OH_HOST_SYSTEMD_UNITS`` and validated before execution.
"""

from __future__ import annotations

import asyncio
import os
import platform
import re
import socket
import time
from pathlib import Path
from typing import Any

from app.core.config import settings


class HostMetricsError(RuntimeError):
    """A fixed command is unavailable or its output cannot be parsed."""


FIXED_COMMANDS: dict[str, tuple[str, ...]] = {
    "df": ("df", "-P", "-k"),
    "ps": ("ps", "-eo", "pid,ppid,%cpu,%mem,rss,comm"),
    "vm_stat": ("vm_stat",),
    "sysctl_memsize": ("sysctl", "-n", "hw.memsize"),
    "sysctl_pagesize": ("sysctl", "-n", "hw.pagesize"),
    "sysctl_swap": ("sysctl", "-n", "vm.swapusage"),
    "sysctl_boottime": ("sysctl", "-n", "kern.boottime"),
    "docker_ps": (
        "docker",
        "ps",
        "-a",
        "--format",
        "{{.Names}}\t{{.Status}}\t{{.Image}}",
    ),
    "systemctl_is_active": ("systemctl", "is-active"),
}

_UNIT_RE = re.compile(r"^[A-Za-z0-9_.@:-]+$")
_BOOTTIME_RE = re.compile(r"sec = (\d+)")
_SWAP_RE = re.compile(
    r"total = ([\d.]+)([MG]),?\s+used = ([\d.]+)([MG]),?\s+free = ([\d.]+)([MG])"
)
_SKIP_FILESYSTEMS = {"devfs", "none", "tmpfs", "udev"}


def _timeout_seconds() -> float:
    return max(1.0, float(settings.host_command_timeout_seconds))


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise HostMetricsError(f"无法读取 {path}") from exc


async def run_fixed_command(name: str, *extra: str, check: bool = True) -> str:
    """Run an allowlisted command with no shell and return stdout.

    ``extra`` is rejected for every command except ``systemctl_is_active`` so a
    handler cannot smuggle arbitrary arguments into the pre-packaged command.
    """

    base = FIXED_COMMANDS.get(name)
    if base is None:
        raise HostMetricsError(f"未注册的固定命令：{name}")
    if extra and name != "systemctl_is_active":
        raise HostMetricsError(f"命令 {name} 不接受额外参数")
    args = (*base, *extra)
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise HostMetricsError(f"命令不可用：{args[0]}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=_timeout_seconds()
        )
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise HostMetricsError(f"命令执行超时：{args[0]}") from exc
    text = stdout.decode("utf-8", errors="replace")
    if check and proc.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()[:200]
        raise HostMetricsError(
            f"命令执行失败（{args[0]}，exit={proc.returncode}）：{detail}"
        )
    return text


# ------------------------------------------------------------------ memory


def parse_meminfo(text: str) -> dict[str, int]:
    """Parse ``/proc/meminfo`` into bytes (source values are kB)."""

    values: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        parts = rest.strip().split()
        if parts and parts[0].isdigit():
            values[key.strip()] = int(parts[0]) * 1024
    return values


def parse_vm_stat(text: str) -> dict[str, int]:
    """Parse macOS ``vm_stat`` page counters (units are pages)."""

    pages: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        raw = rest.strip().rstrip(".")
        if raw.isdigit():
            pages[key.strip()] = int(raw)
    return pages


def _memory_payload(
    *,
    total: int,
    used: int,
    available: int,
    free: int,
    buffers: int,
    cached: int,
    swap_total: int,
    swap_free: int,
) -> dict[str, Any]:
    swap_used = max(0, swap_total - swap_free)
    return {
        "total_bytes": total,
        "used_bytes": used,
        "available_bytes": available,
        "free_bytes": free,
        "buffers_bytes": buffers,
        "cached_bytes": cached,
        "percent_used": round(used / total * 100, 1) if total else 0.0,
        "swap_total_bytes": swap_total,
        "swap_used_bytes": swap_used,
        "swap_free_bytes": swap_free,
        "swap_percent_used": (
            round(swap_used / swap_total * 100, 1) if swap_total else 0.0
        ),
    }


def _linux_memory() -> dict[str, Any]:
    info = parse_meminfo(_read_text("/proc/meminfo"))
    total = info.get("MemTotal", 0)
    available = info.get("MemAvailable")
    if available is None:
        available = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)
    available = min(total, available) if total else available
    return _memory_payload(
        total=total,
        used=max(0, total - available),
        available=available,
        free=info.get("MemFree", 0),
        buffers=info.get("Buffers", 0),
        cached=info.get("Cached", 0) + info.get("SReclaimable", 0),
        swap_total=info.get("SwapTotal", 0),
        swap_free=info.get("SwapFree", 0),
    )


def _parse_swap(text: str) -> tuple[int, int]:
    match = _SWAP_RE.search(text)
    if match is None:
        return 0, 0

    def size(value: str, unit: str) -> int:
        factor = 1024**3 if unit == "G" else 1024**2
        return int(float(value) * factor)

    total = size(match.group(1), match.group(2))
    free = size(match.group(5), match.group(6))
    return total, free


async def _darwin_memory() -> dict[str, Any]:
    memsize, pagesize, vm_stat, swap = await asyncio.gather(
        run_fixed_command("sysctl_memsize"),
        run_fixed_command("sysctl_pagesize"),
        run_fixed_command("vm_stat"),
        run_fixed_command("sysctl_swap"),
    )
    total = int(memsize.strip() or 0)
    page_size = int(pagesize.strip() or 0)
    pages = parse_vm_stat(vm_stat)
    free = pages.get("Pages free", 0) * page_size
    inactive = pages.get("Pages inactive", 0) * page_size
    speculative = pages.get("Pages speculative", 0) * page_size
    available = min(total, free + inactive + speculative) if total else 0
    swap_total, swap_free = _parse_swap(swap)
    return _memory_payload(
        total=total,
        used=max(0, total - available),
        available=available,
        free=free,
        buffers=0,
        cached=inactive,
        swap_total=swap_total,
        swap_free=swap_free,
    )


async def memory_snapshot() -> dict[str, Any]:
    system = platform.system()
    if system == "Linux":
        return _linux_memory()
    if system == "Darwin":
        return await _darwin_memory()
    raise HostMetricsError(f"暂不支持的操作系统：{system}")


# ------------------------------------------------------- load / uptime


def load_average() -> dict[str, float | None]:
    try:
        one, five, fifteen = os.getloadavg()
    except OSError:
        return {"1m": None, "5m": None, "15m": None}
    return {
        "1m": round(one, 2),
        "5m": round(five, 2),
        "15m": round(fifteen, 2),
    }


async def uptime_seconds() -> int | None:
    system = platform.system()
    try:
        if system == "Linux":
            return int(float(_read_text("/proc/uptime").split()[0]))
        if system == "Darwin":
            text = await run_fixed_command("sysctl_boottime")
            match = _BOOTTIME_RE.search(text)
            if match is not None:
                return max(0, int(time.time()) - int(match.group(1)))
    except (HostMetricsError, ValueError, IndexError):
        return None
    return None


# ------------------------------------------------------------------ disk


def parse_df(text: str) -> list[dict[str, Any]]:
    """Parse ``df -P -k`` output; pseudo filesystems are filtered out."""

    rows: list[dict[str, Any]] = []
    for line in text.splitlines()[1:]:
        parts = line.split(maxsplit=5)
        if len(parts) < 6:
            continue
        filesystem, total_kb, used_kb, available_kb, capacity, mount = parts
        if not (total_kb.isdigit() and used_kb.isdigit() and available_kb.isdigit()):
            continue
        total = int(total_kb) * 1024
        used = int(used_kb) * 1024
        available = int(available_kb) * 1024
        if total <= 0 or filesystem in _SKIP_FILESYSTEMS:
            continue
        percent = (
            int(capacity.rstrip("%"))
            if capacity.endswith("%")
            else round(used / total * 100, 1)
        )
        rows.append(
            {
                "filesystem": filesystem,
                "mount": mount,
                "total_bytes": total,
                "used_bytes": used,
                "available_bytes": available,
                "percent_used": percent,
            }
        )
    return rows


async def disk_mounts() -> list[dict[str, Any]]:
    return parse_df(await run_fixed_command("df"))


# --------------------------------------------------------------- processes


def parse_ps(text: str) -> list[dict[str, Any]]:
    """Parse ``ps -eo pid,ppid,%cpu,%mem,rss,comm`` snapshots."""

    rows: list[dict[str, Any]] = []
    lines = [line for line in text.splitlines() if line.strip()]
    for line in lines[1:]:
        parts = line.split(maxsplit=5)
        if len(parts) < 6:
            continue
        pid, ppid, cpu, memory, rss, name = parts
        try:
            rows.append(
                {
                    "pid": int(pid),
                    "ppid": int(ppid),
                    "name": name.strip(),
                    "cpu_percent": float(cpu),
                    "memory_percent": float(memory),
                    "rss_bytes": int(rss) * 1024,
                }
            )
        except ValueError:
            continue
    return rows


async def process_snapshot() -> list[dict[str, Any]]:
    return parse_ps(await run_fixed_command("ps"))


async def top_processes(
    *, sort: str = "memory", limit: int = 10
) -> list[dict[str, Any]]:
    rows = await process_snapshot()
    key = "cpu_percent" if sort == "cpu" else "rss_bytes"
    rows.sort(key=lambda row: (row[key], row["rss_bytes"]), reverse=True)
    return rows[: max(1, limit)]


# ---------------------------------------------------------------- services


async def _docker_services(include_stopped: bool) -> dict[str, Any]:
    try:
        text = await run_fixed_command("docker_ps")
    except HostMetricsError as exc:
        return {"available": False, "error": str(exc), "containers": []}
    containers: list[dict[str, Any]] = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name, status = parts[0].strip(), parts[1].strip()
        image = parts[2].strip() if len(parts) > 2 else ""
        running = status.lower().startswith("up")
        if not include_stopped and not running:
            continue
        containers.append(
            {
                "name": name,
                "status": status,
                "image": image,
                "running": running,
            }
        )
    return {"available": True, "error": "", "containers": containers}


async def _systemd_services() -> dict[str, Any]:
    units = [item.strip() for item in (settings.host_systemd_units or "").split(",") if item.strip()]
    if not units:
        return {
            "available": False,
            "error": "未配置 OH_HOST_SYSTEMD_UNITS",
            "units": [],
        }
    rows: list[dict[str, Any]] = []
    for unit in units:
        if _UNIT_RE.match(unit) is None:
            rows.append(
                {
                    "name": unit,
                    "state": "invalid",
                    "running": False,
                    "error": "单元名称不合法",
                }
            )
            continue
        try:
            state = (
                await run_fixed_command("systemctl_is_active", unit, check=False)
            ).strip() or "unknown"
        except HostMetricsError as exc:
            return {"available": False, "error": str(exc), "units": rows}
        rows.append(
            {
                "name": unit,
                "state": state,
                "running": state == "active",
                "error": "",
            }
        )
    return {"available": True, "error": "", "units": rows}


async def service_snapshot(*, include_stopped: bool = True) -> dict[str, Any]:
    docker, systemd = await asyncio.gather(
        _docker_services(include_stopped), _systemd_services()
    )
    return {"docker": docker, "systemd": systemd}


# ---------------------------------------------------------------- overview


async def overview_snapshot() -> dict[str, Any]:
    data: dict[str, Any] = {
        "hostname": socket.gethostname(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count() or 0,
        "load": load_average(),
        "uptime_seconds": await uptime_seconds(),
    }
    try:
        data["memory"] = await memory_snapshot()
    except HostMetricsError as exc:
        data["memory"] = None
        data["memory_error"] = str(exc)
    try:
        mounts = await disk_mounts()
        data["disk_count"] = len(mounts)
        data["disk_root"] = next(
            (row for row in mounts if row["mount"] == "/"),
            mounts[0] if mounts else None,
        )
    except HostMetricsError as exc:
        data["disk_count"] = 0
        data["disk_root"] = None
        data["disk_error"] = str(exc)
    try:
        data["process_count"] = len(await process_snapshot())
    except HostMetricsError as exc:
        data["process_count"] = None
        data["process_error"] = str(exc)
    return data