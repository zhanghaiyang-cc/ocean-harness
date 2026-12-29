from __future__ import annotations

from typing import Any

from sqlalchemy import false

from app.core.errors import ServiceError


def scope_filter(column: Any, ids: frozenset[str] | None) -> list[Any]:
    """None means unrestricted; an empty set means no rows."""
    if ids is None:
        return []
    if not ids:
        return [false()]
    return [column.in_(list(ids))]


def ensure_agent_in_scope(agent_scope: frozenset[str] | None, agent_id: str) -> None:
    if agent_scope is not None and agent_id not in agent_scope:
        raise ServiceError("无权访问该 Agent", 403)