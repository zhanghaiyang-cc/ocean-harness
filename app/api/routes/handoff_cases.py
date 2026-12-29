from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.deps import Principal, SessionDep, require_permission
from app.core.errors import ServiceError
from app.core.limits import ChatMessageText
from app.models.handoff import HandoffCase, MessageOutbox
from app.services.handoff_cases import HandoffCaseService
from app.services.message_outbox import MessageOutboxService, publish

router = APIRouter(prefix="/handoff-cases", tags=["handoff-cases"])

HANDOFF_VIEW = require_permission("session:view")
HANDOFF_MANAGE = require_permission("session:manage")


class HandoffCaseStatusUpdate(BaseModel):
    status: str = Field(min_length=1, max_length=20)
    assignee: str | None = Field(default=None, max_length=80)


class HandoffReplyRequest(BaseModel):
    content: ChatMessageText = Field(min_length=1)


def _reply_out(row: MessageOutbox) -> dict[str, Any]:
    return {
        "id": row.id,
        "case_id": row.handoff_case_public_id,
        "session_id": row.session_id,
        "message_id": row.message_id,
        "content": row.content,
        "content_type": row.content_type,
        "status": row.status,
        "operator_id": row.operator_id,
        "operator_name": row.operator_name,
        "created_at": row.created_at,
        "consumed_at": row.consumed_at,
    }


def _case_out(row: HandoffCase) -> dict[str, Any]:
    return {
        "id": row.id,
        "case_public_id": row.case_public_id,
        "scenario_id": row.scenario_id,
        "agent_id": row.agent_id,
        "session_id": row.session_id,
        "user_id": row.user_id,
        "api_key_id": row.api_key_id,
        "user_message_id": row.user_message_id,
        "assistant_message_id": row.assistant_message_id,
        "kind": row.kind,
        "code": row.code,
        "reason": row.reason,
        "suggested_reply": row.suggested_reply,
        "suggested_actions": list(row.suggested_actions or []),
        "status": row.status,
        "assignee": row.assignee,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "finished_at": row.finished_at,
    }


@router.get("", dependencies=[Depends(HANDOFF_VIEW)])
async def list_handoff_cases(
    session: SessionDep,
    status: str = Query("", description="pending_human / in_progress / closed"),
    kind: str = Query("", description="refuse / handoff"),
    scenario_id: str = Query(""),
    session_id: str = Query(""),
    keyword: str = Query(""),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    rows, total = await HandoffCaseService(session).list_page(
        status=status,
        kind=kind,
        scenario_id=scenario_id,
        session_id=session_id,
        keyword=keyword,
        offset=offset,
        limit=limit,
    )
    return {"items": [_case_out(row) for row in rows], "total": total}


@router.get("/pending-count", dependencies=[Depends(HANDOFF_VIEW)])
async def pending_handoff_count(session: SessionDep) -> dict[str, int]:
    return {"count": await HandoffCaseService(session).count_pending()}


@router.get("/{case_id}", dependencies=[Depends(HANDOFF_VIEW)])
async def get_handoff_case(case_id: str, session: SessionDep) -> dict[str, Any]:
    service = HandoffCaseService(session)
    row = await service.get_by_public_id(case_id) or await service.get(case_id)
    if row is None:
        raise ServiceError("handoff case not found", 404)
    return _case_out(row)


@router.post("/{case_id}/reply")
async def reply_to_handoff_case(
    case_id: str,
    payload: HandoffReplyRequest,
    session: SessionDep,
    principal: Principal = Depends(HANDOFF_MANAGE),
) -> dict[str, Any]:
    service = HandoffCaseService(session)
    row = await service.get_by_public_id(case_id) or await service.get(case_id)
    if row is None:
        raise ServiceError("handoff case not found", 404)
    outbox = await MessageOutboxService(session).create_for_case(
        row,
        content=payload.content,
        operator_id=str(principal.user.id),
        operator_name=principal.user.display_name or principal.user.username,
    )
    await session.commit()
    await session.refresh(outbox)
    publish(outbox)
    return _reply_out(outbox)


@router.get("/{case_id}/replies", dependencies=[Depends(HANDOFF_VIEW)])
async def list_handoff_replies(
    case_id: str, session: SessionDep
) -> dict[str, Any]:
    service = HandoffCaseService(session)
    row = await service.get_by_public_id(case_id) or await service.get(case_id)
    if row is None:
        raise ServiceError("handoff case not found", 404)
    items = await MessageOutboxService(session).list_by_case(row.id)
    return {"items": [_reply_out(item) for item in items], "total": len(items)}


@router.patch("/{case_id}", dependencies=[Depends(HANDOFF_MANAGE)])
async def update_handoff_case(
    case_id: str, payload: HandoffCaseStatusUpdate, session: SessionDep
) -> dict[str, Any]:
    service = HandoffCaseService(session)
    row = await service.get_by_public_id(case_id) or await service.get(case_id)
    if row is None:
        raise ServiceError("handoff case not found", 404)
    await service.update_status(row, status=payload.status, assignee=payload.assignee)
    await session.commit()
    await session.refresh(row)
    return _case_out(row)
