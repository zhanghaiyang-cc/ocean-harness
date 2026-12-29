from typing import Annotated, Any, Literal

from fastmcp import Context, FastMCP
from fastmcp.tools import ToolResult
from loguru import logger
from pydantic import Field

from app.core.config import settings as harness_settings
from app.mcp.tools import host_monitor as builtin
from mcp_hub.credentials import get_config
from mcp_hub.envelope import to_tool_result
from mcp_hub.settings import get_settings

CONFIG_KEY = "host_monitor"
META = {"oh": {"resultMode": "passthrough", "crossScenario": True}}


async def _apply_config() -> None:
    """DB 配置优先，且**每次都回填 effective 值**：配置行删除/字段缺失时自动退回 env 默认。

    改写的是 Hub 进程内的 harness settings 单例（实测可赋值），host_metrics 在调用时才读
    （app/services/host_metrics.py:55-56,376），因此生效范围仅本进程，不影响 harness。
    """
    defaults = get_settings()
    values = await get_config(CONFIG_KEY)
    units = values.get("systemd_units")
    harness_settings.host_systemd_units = units if isinstance(units, str) else defaults.host_systemd_units
    timeout = values.get("command_timeout_seconds")
    if timeout is None:
        harness_settings.host_command_timeout_seconds = defaults.host_command_timeout_seconds
    else:
        try:
            harness_settings.host_command_timeout_seconds = max(1.0, float(timeout))
        except (TypeError, ValueError):
            harness_settings.host_command_timeout_seconds = defaults.host_command_timeout_seconds
            logger.warning("[mcp_hub] host_monitor.command_timeout_seconds 非法，沿用回退值")


async def _run(definition, arguments: dict[str, Any]) -> ToolResult:
    await _apply_config()
    return to_tool_result(await definition.handler(arguments))


def register(mcp: FastMCP) -> int:
    overview, memory, disk = builtin.HOST_OVERVIEW, builtin.HOST_MEMORY, builtin.HOST_DISK
    top, services = builtin.HOST_TOP_PROCESSES, builtin.HOST_SERVICE_STATUS

    @mcp.tool(name=overview.id, description=overview.description,
              annotations={"readOnlyHint": True}, meta=META)
    async def host_overview(ctx: Context) -> ToolResult:
        return await _run(overview, {})

    @mcp.tool(name=memory.id, description=memory.description,
              annotations={"readOnlyHint": True}, meta=META)
    async def host_memory(
        ctx: Context,
        top: Annotated[int, Field(description="附带返回的内存 Top N 进程，0 表示不返回，默认 10，最大 30")] = 10,
    ) -> ToolResult:
        return await _run(memory, {"top": top})

    @mcp.tool(name=disk.id, description=disk.description,
              annotations={"readOnlyHint": True}, meta=META)
    async def host_disk(
        ctx: Context,
        limit: Annotated[int, Field(description="最多返回多少个挂载点，默认 20，最大 100")] = 20,
    ) -> ToolResult:
        return await _run(disk, {"limit": limit})

    @mcp.tool(name=top.id, description=top.description,
              annotations={"readOnlyHint": True}, meta=META)
    async def host_top_processes(
        ctx: Context,
        sort: Annotated[Literal["memory", "cpu"], Field(description="排序维度，默认 memory（按 RSS）")] = "memory",
        limit: Annotated[int, Field(description="返回前 N 个进程，默认 10，最大 30")] = 10,
    ) -> ToolResult:
        return await _run(top, {"sort": sort, "limit": limit})

    @mcp.tool(name=services.id, description=services.description,
              annotations={"readOnlyHint": True}, meta=META)
    async def host_service_status(
        ctx: Context,
        include_stopped: Annotated[bool, Field(description="是否包含已停止的 Docker 容器，默认 true")] = True,
    ) -> ToolResult:
        return await _run(services, {"include_stopped": include_stopped})

    return len(builtin.HOST_MONITOR_TOOLS)