"""Runtime snapshot of admin overrides for tool result modes."""

from __future__ import annotations

from loguru import logger

VALID_RESULT_MODES = frozenset({"reference", "passthrough"})

_overrides: dict[str, str] = {}


def effective_result_mode(tool_id: str, default: str = "reference") -> str:
    return _overrides.get(tool_id, default)


async def load() -> None:
    from sqlalchemy import select

    from app.core.database import SessionLocal
    from app.models.tool_result_mode import McpToolResultMode

    try:
        async with SessionLocal() as session:
            rows = (
                (await session.execute(select(McpToolResultMode))).scalars().all()
            )
    except Exception as exc:  # noqa: BLE001 - override load failure must not block startup
        logger.warning("[mcp] result mode overrides load failed: {}", str(exc)[:200])
        return
    _overrides.clear()
    for row in rows:
        if row.result_mode in VALID_RESULT_MODES:
            _overrides[row.tool_id] = row.result_mode


def set_override(tool_id: str, result_mode: str) -> None:
    if result_mode in VALID_RESULT_MODES:
        _overrides[tool_id] = result_mode


def clear_override(tool_id: str) -> None:
    _overrides.pop(tool_id, None)


def reset_state_for_tests() -> None:
    _overrides.clear()
