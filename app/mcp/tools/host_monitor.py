"""Read-only host monitoring tools backed by pre-packaged commands.

The model only chooses filters (sort order, limits, include-stopped). It can
never pass a shell command or arguments into the command line; see
:mod:`app.services.host_metrics` for the fixed command allowlist.
"""

from __future__ import annotations

from typing import Any

from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import McpToolDefinition
from app.services import host_metrics
from app.services.host_metrics import HostMetricsError

MIB = 1024**2
GIB = 1024**3
DISK_WARN_PERCENT = 85
MEMORY_WARN_PERCENT = 85


def _clamp(value: Any, *, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _size(value: Any) -> str:
    number = float(value or 0)
    if number >= GIB:
        return f"{number / GIB:.1f} GiB"
    if number >= MIB:
        return f"{number / MIB:.1f} MiB"
    return f"{number / 1024:.0f} KiB"


def _percent(value: Any) -> str:
    return f"{float(value or 0):.1f}%"


def _bool(value: Any, *, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _duration(seconds: int | None) -> str:
    if seconds is None:
        return "未知"
    days, rest = divmod(max(0, seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}天{hours}小时{minutes}分"
    if hours:
        return f"{hours}小时{minutes}分"
    return f"{minutes}分"


def _memory_lines(memory: dict[str, Any]) -> list[str]:
    lines = [
        f"内存总量：{_size(memory.get('total_bytes'))}",
        f"已用：{_size(memory.get('used_bytes'))}（{_percent(memory.get('percent_used'))}）"
        f" / 可用：{_size(memory.get('available_bytes'))}",
        f"空闲：{_size(memory.get('free_bytes'))}，缓存：{_size(memory.get('cached_bytes'))}，"
        f"缓冲：{_size(memory.get('buffers_bytes'))}",
        f"交换：总 {_size(memory.get('swap_total_bytes'))}，"
        f"已用 {_size(memory.get('swap_used_bytes'))}"
        f"（{_percent(memory.get('swap_percent_used'))}）",
    ]
    if float(memory.get("percent_used") or 0) >= MEMORY_WARN_PERCENT:
        lines.append(
            f"注意：内存使用率已达 {_percent(memory.get('percent_used'))}，"
            "请关注占用较高的进程。"
        )
    return lines


def _process_lines(processes: list[dict[str, Any]]) -> list[str]:
    lines = []
    for item in processes:
        lines.append(
            f"  PID {item['pid']:<7} {item['name'][:32]:<32} "
            f"RSS {_size(item['rss_bytes']):>10}  "
            f"内存 {_percent(item['memory_percent'])}  "
            f"CPU {_percent(item['cpu_percent'])}"
        )
    return lines


async def handle_host_overview(arguments: dict[str, Any] | None) -> dict[str, Any]:
    try:
        data = await host_metrics.overview_snapshot()
    except HostMetricsError as exc:
        return tool_error(f"主机概览获取失败：{exc}")

    load = data.get("load") or {}
    load_text = (
        f"{load.get('1m')} / {load.get('5m')} / {load.get('15m')}"
        if load.get("1m") is not None
        else "不可用"
    )
    lines = [
        f"主机：{data['hostname']}"
        f"（{data['system']} {data['release']} {data['machine']}）",
        f"CPU：{data['cpu_count']} 核，负载（1/5/15 分钟）：{load_text}",
        f"运行时长：{_duration(data.get('uptime_seconds'))}",
    ]
    memory = data.get("memory")
    if memory:
        lines.append(
            f"内存：总 {_size(memory.get('total_bytes'))}，"
            f"已用 {_size(memory.get('used_bytes'))}"
            f"（{_percent(memory.get('percent_used'))}），"
            f"可用 {_size(memory.get('available_bytes'))}"
        )
        lines.append(
            f"交换：已用 {_size(memory.get('swap_used_bytes'))}"
            f"（{_percent(memory.get('swap_percent_used'))}）"
        )
    else:
        lines.append(f"内存：获取失败（{data.get('memory_error') or '未知原因'}）")
    disk = data.get("disk_root")
    if disk:
        lines.append(
            f"根分区 {disk['mount']}：总 {_size(disk['total_bytes'])}，"
            f"已用 {_size(disk['used_bytes'])}（{_percent(disk['percent_used'])}），"
            f"可用 {_size(disk['available_bytes'])}"
        )
    else:
        lines.append(f"磁盘：获取失败（{data.get('disk_error') or '未知原因'}）")
    process_count = data.get("process_count")
    lines.append(
        f"进程数：{process_count}"
        if process_count is not None
        else f"进程数：获取失败（{data.get('process_error') or '未知原因'}）"
    )
    return tool_ok("\n".join(lines), data, usable=True)


async def handle_host_memory(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    top = _clamp(args.get("top"), default=10, low=0, high=30)
    try:
        memory = await host_metrics.memory_snapshot()
        processes = (
            await host_metrics.top_processes(sort="memory", limit=top) if top else []
        )
    except HostMetricsError as exc:
        return tool_error(f"内存信息获取失败：{exc}")

    lines = _memory_lines(memory)
    if top:
        lines.append(f"内存占用最高的 {len(processes)} 个进程：")
        lines.extend(_process_lines(processes))
    return tool_ok(
        "\n".join(lines),
        {"memory": memory, "top_processes": processes},
        usable=True,
    )


async def handle_host_disk(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    limit = _clamp(args.get("limit"), default=20, low=1, high=100)
    try:
        mounts = await host_metrics.disk_mounts()
    except HostMetricsError as exc:
        return tool_error(f"磁盘信息获取失败：{exc}")

    total = len(mounts)
    mounts.sort(key=lambda row: row["percent_used"], reverse=True)
    shown = mounts[:limit]
    lines = [f"共 {total} 个磁盘挂载点" + (f"，按使用率倒序展示 {len(shown)} 个：" if total else "：")]
    for item in shown:
        lines.append(
            f"  {item['mount']}（{item['filesystem']}）："
            f"总 {_size(item['total_bytes'])}，"
            f"已用 {_size(item['used_bytes'])}（{_percent(item['percent_used'])}），"
            f"可用 {_size(item['available_bytes'])}"
        )
    high = [row for row in mounts if row["percent_used"] >= DISK_WARN_PERCENT]
    if high:
        names = "、".join(f"{row['mount']}（{_percent(row['percent_used'])}）" for row in high[:10])
        lines.append(f"注意：以下挂载点使用率超过 {DISK_WARN_PERCENT}%：{names}")
    return tool_ok(
        "\n".join(lines),
        {"mounts": shown, "total": total, "high_usage": high},
        usable=True,
    )


async def handle_host_top_processes(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    sort = str(args.get("sort") or "memory").strip().lower()
    if sort not in {"memory", "cpu"}:
        sort = "memory"
    limit = _clamp(args.get("limit"), default=10, low=1, high=30)
    try:
        processes = await host_metrics.top_processes(sort=sort, limit=limit)
    except HostMetricsError as exc:
        return tool_error(f"进程信息获取失败：{exc}")

    label = "内存（RSS）" if sort == "memory" else "CPU"
    lines = [f"按{label}排序的 Top {len(processes)} 进程："]
    lines.extend(_process_lines(processes))
    return tool_ok(
        "\n".join(lines),
        {"sort": sort, "processes": processes},
        usable=True,
    )


async def handle_host_service_status(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    include_stopped = _bool(args.get("include_stopped"), default=True)
    try:
        data = await host_metrics.service_snapshot(include_stopped=include_stopped)
    except HostMetricsError as exc:
        return tool_error(f"服务状态获取失败：{exc}")

    lines: list[str] = []
    docker = data["docker"]
    if docker["available"]:
        containers = docker["containers"]
        running = sum(1 for item in containers if item["running"])
        lines.append(
            f"Docker：{len(containers)} 个容器（运行 {running} / 停止 {len(containers) - running}）"
        )
        for item in containers:
            lines.append(
                f"  - {item['name']}：{item['status']}"
                f"{'' if item['running'] else '（未运行）'}"
            )
    else:
        lines.append(f"Docker：不可用（{docker['error']}）")

    systemd = data["systemd"]
    if systemd["available"]:
        units = systemd["units"]
        running = sum(1 for item in units if item["running"])
        lines.append(f"systemd：{len(units)} 个单元（运行 {running} / 未运行 {len(units) - running}）")
        for item in units:
            suffix = f"（{item['error']}）" if item.get("error") else ""
            lines.append(f"  - {item['name']}：{item['state']}{suffix}")
    else:
        lines.append(f"systemd：未检查（{systemd['error']}）")
    return tool_ok("\n".join(lines), data, usable=True)


HOST_OVERVIEW = McpToolDefinition(
    id="host_overview",
    title="主机运行概览",
    description=(
        "查看当前服务器的主机名、系统版本、CPU 核数、1/5/15 分钟负载、运行时长、"
        "内存使用率、交换分区、根分区磁盘占用和进程数量。"
        "用于服务器巡检开场，或回答“服务器现在怎么样”“内存/磁盘还够吗”。"
    ),
    remark="主机监控：只读；固定命令 df/ps + /proc 或 vm_stat，不接受 shell 片段。",
    input_schema={"type": "object", "properties": {}},
    output_schema={"type": "object"},
    handler=handle_host_overview,
    result_mode="passthrough",
    read_only=True,
    parallel_safe=True,
    cross_scenario=True,
)

HOST_MEMORY = McpToolDefinition(
    id="host_memory",
    title="内存使用情况",
    description=(
        "查看内存总量、已用、可用、空闲、缓存、缓冲和交换分区使用率，"
        "并默认附带按 RSS 排名前 10 的进程。"
        "用于回答“内存用了多少”“有没有内存压力”“谁最占内存”。"
    ),
    remark=(
        "主机监控：Linux 读 /proc/meminfo，macOS 回退 vm_stat/sysctl；"
        "进程数据来自 ps，容器内仅能看到容器自身进程。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "top": {
                "type": "integer",
                "description": "附带返回的内存 Top N 进程，0 表示不返回，默认 10，最大 30",
            }
        },
    },
    output_schema={"type": "object"},
    handler=handle_host_memory,
    result_mode="passthrough",
    read_only=True,
    parallel_safe=True,
    cross_scenario=True,
)

HOST_DISK = McpToolDefinition(
    id="host_disk",
    title="磁盘使用情况",
    description=(
        "按挂载点查看磁盘总量、已用、可用和使用率，默认按使用率从高到低排序，"
        "并标记使用率超过 85% 的挂载点。用于回答“磁盘满了吗”“哪个分区快不够用了”。"
    ),
    remark="主机监控：解析 df -P -k，已过滤 tmpfs/devfs 等非磁盘文件系统。",
    input_schema={
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "description": "最多返回多少个挂载点，默认 20，最大 100",
            }
        },
    },
    output_schema={"type": "object"},
    handler=handle_host_disk,
    result_mode="passthrough",
    read_only=True,
    parallel_safe=True,
    cross_scenario=True,
)

HOST_TOP_PROCESSES = McpToolDefinition(
    id="host_top_processes",
    title="进程资源排行",
    description=(
        "按内存（RSS）或 CPU 使用率排序列出当前占用最高的进程，"
        "包含 PID、进程名、CPU%、内存% 和 RSS。用于定位资源占用异常的进程。"
    ),
    remark="主机监控：ps 全量快照后在本地排序，避免不同平台的排序参数差异。",
    input_schema={
        "type": "object",
        "properties": {
            "sort": {
                "type": "string",
                "enum": ["memory", "cpu"],
                "description": "排序维度，默认 memory（按 RSS）",
            },
            "limit": {
                "type": "integer",
                "description": "返回前 N 个进程，默认 10，最大 30",
            },
        },
    },
    output_schema={"type": "object"},
    handler=handle_host_top_processes,
    result_mode="passthrough",
    read_only=True,
    parallel_safe=True,
    cross_scenario=True,
)

HOST_SERVICE_STATUS = McpToolDefinition(
    id="host_service_status",
    title="服务运行状态",
    description=(
        "汇总本机 Docker 容器和已配置 systemd 服务的运行状态。"
        "Docker 容器自动发现；systemd 单元只检查 OH_HOST_SYSTEMD_UNITS 白名单。"
        "用于回答“MySQL/Meilisearch 等服务是否在运行”“哪些容器挂了”。"
    ),
    remark=(
        "主机监控：docker ps 自动发现容器；systemd 仅检查部署配置的单元，"
        "单元名经白名单校验后作为固定命令参数传入，不经过 shell。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "include_stopped": {
                "type": "boolean",
                "description": "是否包含已停止的 Docker 容器，默认 true",
            }
        },
    },
    output_schema={"type": "object"},
    handler=handle_host_service_status,
    result_mode="passthrough",
    read_only=True,
    parallel_safe=True,
    cross_scenario=True,
)

HOST_MONITOR_TOOLS: tuple[McpToolDefinition, ...] = (
    HOST_OVERVIEW,
    HOST_MEMORY,
    HOST_DISK,
    HOST_TOP_PROCESSES,
    HOST_SERVICE_STATUS,
)