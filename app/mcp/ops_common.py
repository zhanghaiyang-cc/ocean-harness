"""Shared helpers for the admin operations MCP tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.core.errors import ServiceError
from app.mcp.envelope import tool_error
from app.mcp.models import McpToolDefinition

TEXT_ROW_LIMIT = 20


class OpsArgumentError(ServiceError):
    pass


def _str(value: Any, default: str = "") -> str:
    return default if value is None else str(value).strip()


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise OpsArgumentError(f"数值格式不正确: {value}") from exc


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "是"}


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    tz = ZoneInfo(settings.usage_timezone)
    return value.replace(tzinfo=UTC).astimezone(tz).isoformat()


def _tokens(value: Any) -> str:
    return f"{int(value or 0):,}"


def _money(value: Any) -> str:
    return f"{float(value or 0):.2f}"


def _ops_handler(
    func: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
) -> Callable[[dict[str, Any] | None], Awaitable[dict[str, Any]]]:
    async def wrapper(arguments: dict[str, Any] | None) -> dict[str, Any]:
        try:
            return await func(arguments or {})
        except ServiceError as exc:
            # Never roll back here: the pipeline shares this session, and a
            # rollback expires its ORM objects, breaking the rest of the turn.
            return tool_error(exc.message)

    return wrapper


def _list_lines(
    header: str,
    items: list[dict[str, Any]],
    render: Callable[[dict[str, Any]], str],
) -> list[str]:
    """Render every item: callers already bound rows by their own limit/offset."""
    lines = [header]
    lines.extend(render(item) for item in items)
    return lines


def ops_tool(
    tool_id: str,
    title: str,
    description: str,
    remark: str,
    input_schema: dict[str, Any],
    handler: Callable[[dict[str, Any] | None], Awaitable[dict[str, Any]]],
    *,
    read_only: bool,
    forbidden_in_modes: tuple[str, ...] = (),
) -> McpToolDefinition:
    return McpToolDefinition(
        id=tool_id,
        title=title,
        description=description,
        remark=remark,
        input_schema=input_schema,
        output_schema={"type": "object"},
        handler=handler,
        result_mode="passthrough",
        read_only=read_only,
        cross_scenario=True,
        forbidden_in_modes=forbidden_in_modes,
    )
