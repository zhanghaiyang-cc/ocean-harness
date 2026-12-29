from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select

from app.api.deps import (
    CurrentPrincipal,
    SessionDep,
    ensure_scenario_in_scope,
    ensure_session_in_scope,
    require_permission,
)
from app.api.sse import HEARTBEAT, HEARTBEAT_FRAME, with_heartbeat
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.core.scoping import ensure_agent_in_scope
from app.models.api_key import ApiKey
from app.schemas import (
    ChatAttachmentOut,
    ChatRequest,
    ChatResponse,
    ChatRunOut,
    ChatRunStartOut,
    ChatScopeList,
    ChatScopeOut,
    ChatUserResolveRequest,
    ChatUserResolveResponse,
)
from app.services import chat_runs
from app.services.attachments import sign, store_upload
from app.services.chat import ChatService
from app.services.end_user_ids import (
    ADMIN_DEBUG_SCOPE_ID,
    ADMIN_DEBUG_SCOPE_NAME,
    END_USER_ID_RE,
    resolve_user_ref,
)
from app.services.enterprises import SUPERUSER_DEBUG_ENTERPRISE_NAME
from app.services.sessions import SessionRepository

router = APIRouter(
    prefix="/chat",
    tags=["chat"],
    dependencies=[Depends(require_permission("chat:debug"))],
)

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _sse(seq: int, event: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"id: {seq}\nevent: {event}\ndata: {payload}\n\n"


async def _check_chat_scope(
    session, principal: CurrentPrincipal, payload: ChatRequest
) -> None:
    ensure_agent_in_scope(principal.agent_scope, payload.agent_id)
    if payload.scenario_id:
        await ensure_scenario_in_scope(session, principal, payload.scenario_id)
    if payload.session_id:
        await ensure_session_in_scope(session, principal, payload.session_id)


async def _ensure_run_scope(
    session, principal: CurrentPrincipal, run_id: str
) -> None:
    run = await SessionRepository(session).get_run_by_public_id(run_id)
    if run is None:
        raise ServiceError("run not found", 404)
    await ensure_session_in_scope(session, principal, run.session_id)


async def _resolve_admin_user(
    session, payload: ChatRequest
) -> tuple[str, str, bool]:
    """Return (internal user_id, mapping scope api_key_id, created)."""
    scope = payload.api_key_id.strip()
    bound = None
    if payload.session_id:
        bound = await SessionRepository(session).get(payload.session_id)
        scope = scope or (bound.api_key_id or "")
    ref = payload.user_id.strip()
    if not ref:
        return ((bound.user_id or "") if bound else "", scope, False)
    if END_USER_ID_RE.fullmatch(ref):
        user, created = await resolve_user_ref(
            session, ref=ref, api_key_id=payload.api_key_id, create=False
        )
    else:
        if not scope:
            raise ServiceError("填写业务 user_id 时必须指定 API Key 作用域", 400)
        user, created = await resolve_user_ref(
            session, ref=ref, api_key_id=scope, create=True, source="admin_ref"
        )
    if bound and bound.user_id and bound.user_id != user.id:
        raise ServiceError("会话与用户不匹配", 409)
    await session.commit()
    return user.id, scope, created


def _params(
    payload: ChatRequest,
    *,
    user_id: str = "",
    api_key_id: str = "",
    auto_enterprise_name: str = "",
) -> chat_runs.RunParams:
    external = payload.external_user_id or (
        "" if END_USER_ID_RE.fullmatch(payload.user_id) else payload.user_id
    )
    return chat_runs.RunParams(
        agent_id=payload.agent_id,
        message=payload.message,
        scenario_id=payload.scenario_id,
        session_id=payload.session_id,
        user_id=user_id or payload.user_id,
        external_user_id=external or "admin-ui",
        api_key_id=api_key_id or payload.api_key_id,
        attachments=tuple(item.model_dump() for item in payload.attachments),
        enterprise_id=payload.enterprise_id or "",
        auto_enterprise_name=auto_enterprise_name,
    )


def _debug_enterprise_name(principal: CurrentPrincipal) -> str:
    """Superusers debugging an enterprise scenario auto-init to the built-in org."""
    return SUPERUSER_DEBUG_ENTERPRISE_NAME if principal.is_superuser else ""


@router.post("", response_model=ChatResponse, response_model_exclude_none=True)
async def chat(payload: ChatRequest, principal: CurrentPrincipal) -> ChatResponse:
    async with SessionLocal() as scope_session:
        await _check_chat_scope(scope_session, principal, payload)
        resolved_user_id, scope, _ = await _resolve_admin_user(scope_session, payload)
    prepared = await chat_runs.start_run(
        ChatService,
        _params(
            payload,
            user_id=resolved_user_id,
            api_key_id=scope,
            auto_enterprise_name=_debug_enterprise_name(principal),
        ),
    )
    outcome = await chat_runs.wait(prepared.run_public_id)
    if outcome.result is None:
        raise ServiceError(outcome.error or "对话失败", outcome.status_code)
    terminal = getattr(outcome.result, "terminal", None)
    if isinstance(terminal, dict) and terminal.get("kind") in {"refuse", "handoff"}:
        body = {
            "code": "refused" if terminal["kind"] == "refuse" else "handoff",
            "action": outcome.result.action,
            "terminal": terminal,
            "sessionId": outcome.result.session_id,
            "messageIds": outcome.result.message_ids,
            "requestId": outcome.result.request_id,
        }
        return JSONResponse(
            status_code=451 if terminal["kind"] == "refuse" else 202,
            content=body,
        )
    return ChatResponse(**asdict(outcome.result))


@router.post("/stream")
async def chat_stream(
    payload: ChatRequest, principal: CurrentPrincipal
) -> StreamingResponse:
    async with SessionLocal() as scope_session:
        await _check_chat_scope(scope_session, principal, payload)
        resolved_user_id, scope, _ = await _resolve_admin_user(scope_session, payload)
    prepared = await chat_runs.start_run(
        ChatService,
        _params(
            payload,
            user_id=resolved_user_id,
            api_key_id=scope,
            auto_enterprise_name=_debug_enterprise_name(principal),
        ),
    )

    async def event_stream():
        source = chat_runs.subscribe(prepared.run_public_id, 0)
        async for item in with_heartbeat(source, settings.sse_heartbeat_seconds):
            if item is HEARTBEAT:
                yield HEARTBEAT_FRAME
                continue
            seq, event, data = item
            yield _sse(seq, event, data)

    return StreamingResponse(
        event_stream(), media_type="text/event-stream", headers=SSE_HEADERS
    )


@router.post("/users/resolve", response_model=ChatUserResolveResponse)
async def resolve_chat_user(
    payload: ChatUserResolveRequest, session: SessionDep
) -> ChatUserResolveResponse:
    request = ChatRequest(
        agent_id="",
        message="",
        user_id=payload.user_id,
        api_key_id=payload.api_key_id,
    )
    user_id, scope, created = await _resolve_admin_user(session, request)
    user, _ = await resolve_user_ref(
        session, ref=user_id, api_key_id=scope, create=False
    )
    return ChatUserResolveResponse(
        user_id=user.id,
        external_ref=user.external_ref or "",
        api_key_id=scope,
        created=created,
    )


@router.get("/scopes", response_model=ChatScopeList)
async def list_chat_scopes(session: SessionDep) -> ChatScopeList:
    rows = (
        await session.execute(
            select(ApiKey.id, ApiKey.name)
            .where(ApiKey.is_active.is_(True))
            .order_by(ApiKey.name.asc())
        )
    ).all()
    items = [ChatScopeOut(id=ADMIN_DEBUG_SCOPE_ID, name=ADMIN_DEBUG_SCOPE_NAME)]
    items.extend(
        ChatScopeOut(id=str(row[0]), name=str(row[1] or "")) for row in rows
    )
    return ChatScopeList(items=items)


@router.post("/attachments", response_model=ChatAttachmentOut)
async def upload_attachment(
    session: SessionDep,
    file: UploadFile = File(...),
    user_id: str = Form(...),
    api_key_id: str = Form(""),
) -> ChatAttachmentOut:
    user, _ = await resolve_user_ref(
        session,
        ref=user_id,
        api_key_id=api_key_id,
        create=False,
        source="admin_ref",
    )
    data = await file.read(settings.chat_attachment_max_bytes + 1)
    meta = await store_upload(end_user_id=user.id, name=file.filename or "", data=data)
    return ChatAttachmentOut(**sign(meta))


@router.post("/runs", status_code=202, response_model=ChatRunStartOut)
async def start_chat_run(
    payload: ChatRequest, session: SessionDep, principal: CurrentPrincipal
) -> ChatRunStartOut:
    await _check_chat_scope(session, principal, payload)
    resolved_user_id, scope, _ = await _resolve_admin_user(session, payload)
    prepared = await chat_runs.start_run(
        ChatService,
        _params(
            payload,
            user_id=resolved_user_id,
            api_key_id=scope,
            auto_enterprise_name=_debug_enterprise_name(principal),
        ),
    )
    return ChatRunStartOut(
        run_id=prepared.run_public_id,
        session_id=prepared.session_id,
        user_id=prepared.user_id,
        user_created=prepared.user_created,
        status="running",
        last_seq=1,
        stream_url=f"/api/chat/runs/{prepared.run_public_id}/events",
        enterprise_id=prepared.enterprise_id,
    )


@router.get("/runs/{run_id}", response_model=ChatRunOut)
async def get_chat_run(
    run_id: str, session: SessionDep, principal: CurrentPrincipal
) -> ChatRunOut:
    await _ensure_run_scope(session, principal, run_id)
    return ChatRunOut(**await chat_runs.snapshot(run_id))


@router.get("/runs/{run_id}/events")
async def chat_run_events(
    run_id: str,
    principal: CurrentPrincipal,
    last_event_id: int = Query(0, ge=0),
    last_event_id_header: int = Header(0, alias="Last-Event-ID"),
) -> StreamingResponse:
    # Do not hold a request-scoped session open for the whole SSE connection.
    async with SessionLocal() as scope_session:
        await _ensure_run_scope(scope_session, principal, run_id)
    last_seq = max(last_event_id, last_event_id_header)

    async def event_stream():
        try:
            source = chat_runs.subscribe(run_id, last_seq)
            async for item in with_heartbeat(source, settings.sse_heartbeat_seconds):
                if item is HEARTBEAT:
                    yield HEARTBEAT_FRAME
                    continue
                seq, event, data = item
                yield _sse(seq, event, data)
        except ServiceError as exc:
            yield _sse(0, "error", {"message": exc.message, "status": exc.status_code})

    return StreamingResponse(
        event_stream(), media_type="text/event-stream", headers=SSE_HEADERS
    )


@router.post("/runs/{run_id}/cancel", status_code=202, response_model=ChatRunOut)
async def cancel_chat_run(
    run_id: str, session: SessionDep, principal: CurrentPrincipal
) -> ChatRunOut:
    await _ensure_run_scope(session, principal, run_id)
    return ChatRunOut(**await chat_runs.cancel(run_id))