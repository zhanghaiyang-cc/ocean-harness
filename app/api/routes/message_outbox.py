from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from app.api.deps import Principal, SessionDep, require_permission
from app.core.errors import ServiceError
from app.models.handoff import MessageOutbox
from app.services.message_outbox import MessageOutboxService

router = APIRouter(prefix="/message-outbox", tags=["message-outbox"])

OUTBOX_VIEW = require_permission("session:view")
OUTBOX_MANAGE = require_permission("session:manage")


def _outbox_out(row: MessageOutbox) -> dict[str, Any]:
    return {
        "id": row.id,
        "session_id": row.session_id,
        "scenario_id": row.scenario_id,
        "agent_id": row.agent_id,
        "user_id": row.user_id,
        "case_id": row.handoff_case_public_id,
        "message_id": row.message_id,
        "content": row.content,
        "content_type": row.content_type,
        "status": row.status,
        "operator_id": row.operator_id,
        "operator_name": row.operator_name,
        "created_at": row.created_at,
        "consumed_at": row.consumed_at,
        "cancelled_at": row.cancelled_at,
    }


@router.get("", dependencies=[Depends(OUTBOX_VIEW)])
async def list_outbox(
    session: SessionDep,
    status: str = Query("", description="pending / completed / cancelled"),
    session_id: str = Query(""),
    keyword: str = Query(""),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    service = MessageOutboxService(session)
    rows, total = await service.list_page(
        status=status,
        session_id=session_id,
        keyword=keyword,
        offset=offset,
        limit=limit,
    )
    titles = await service.session_titles([row.session_id for row in rows])
    items = [dict(_outbox_out(row), session_title=titles.get(row.session_id, "")) for row in rows]
    return {"items": items, "total": total}


@router.post("/{outbox_id}/complete")
async def complete_outbox(
    outbox_id: int,
    session: SessionDep,
    _principal: Principal = Depends(OUTBOX_MANAGE),
) -> dict[str, Any]:
    row = await MessageOutboxService(session).complete(outbox_id)
    await session.commit()
    await session.refresh(row)
    return _outbox_out(row)


@router.post("/{outbox_id}/cancel")
async def cancel_outbox(
    outbox_id: int,
    session: SessionDep,
    _principal: Principal = Depends(OUTBOX_MANAGE),
) -> dict[str, Any]:
    row = await MessageOutboxService(session).cancel(outbox_id)
    await session.commit()
    await session.refresh(row)
    return _outbox_out(row)


@router.get("/{outbox_id}", dependencies=[Depends(OUTBOX_VIEW)])
async def get_outbox(outbox_id: int, session: SessionDep) -> dict[str, Any]:
    row = await session.get(MessageOutbox, outbox_id)
    if row is None:
        raise ServiceError("消息不存在", 404)
    return _outbox_out(row)
