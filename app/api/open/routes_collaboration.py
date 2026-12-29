"""Open API: App remotely operates the caller's own workstation(s).

Every endpoint resolves the business ``userId`` inside the caller's API-key
scope; a key may map to many users, so cross-user access must 404.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import SessionDep
from app.api.open.deps import ApiKeyContext, get_api_key_context, get_api_key_context_auth_only
from app.api.open.events import SseResponse, sse_frame
from app.api.sse import HEARTBEAT, HEARTBEAT_FRAME
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.models.collaboration import CollabDevice, CollabEvent
from app.models.end_user import EndUser
from app.services import collaboration as collab
from app.services import runtime
from app.services.attachments import sign
from app.services.end_user_ids import (
    ensure_external_user,
    find_external_user,
    id_kind,
)

router = APIRouter(tags=["Collaboration"])

_COLLAB_OPENAPI = {"x-requires-agent": False, "x-requires-role": False}
ERROR_RESPONSES = {
    400: {"description": "请求参数错误"},
    401: {"description": "API Key 缺失、无效或已吊销"},
    403: {"description": "接口未授权或工作站未开启对应协作权限"},
    404: {"description": "用户/设备/指令不存在"},
    409: {"description": "工作站离线"},
    422: {"description": "字段校验失败"},
}


async def _resolve_user(
    session, ctx: ApiKeyContext, user_id: str, *, create: bool = False
) -> EndUser:
    if ctx.account_user_id:
        if user_id.strip() != ctx.account_user_id:
            raise ServiceError("userId does not match current account", 403)
        user = await session.get(EndUser, ctx.account_user_id)
        if user is None:
            raise ServiceError("用户不存在", 404)
        return user
    # Callers may pass the internal end-user id (e.g. the workstation pairing
    # with the userId returned by /v1/me) or a business ref; both stay scoped
    # to the caller's API key.
    if id_kind(user_id.strip()):
        user = await session.get(EndUser, user_id.strip())
        if user is None or user.api_key_id != ctx.api_key_id:
            raise ServiceError("用户不存在", 404)
        return user
    if create:
        user, _created = await ensure_external_user(
            session, api_key_id=ctx.api_key_id, external_user_id=user_id
        )
        return user
    user = await find_external_user(
        session, api_key_id=ctx.api_key_id, external_user_id=user_id
    )
    if user is None:
        raise ServiceError("用户不存在", 404)
    return user


class CollabCreateSessionRequest(BaseModel):
    user_id: str = Field(alias="userId", min_length=1, max_length=64)
    device_id: str = Field(alias="deviceId", min_length=1, max_length=64)
    workspace_id: str = Field(default="", alias="workspaceId", max_length=64)
    goal: str = Field(min_length=1, max_length=8000)
    title: str = Field(default="", max_length=200)
    model: str = Field(default="", max_length=256)

    model_config = {"populate_by_name": True}


class CollabRenameSessionRequest(BaseModel):
    user_id: str = Field(alias="userId", min_length=1, max_length=64)
    device_id: str = Field(alias="deviceId", min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)

    model_config = {"populate_by_name": True}


class CollabPinSessionRequest(BaseModel):
    user_id: str = Field(alias="userId", min_length=1, max_length=64)
    device_id: str = Field(alias="deviceId", min_length=1, max_length=64)
    pinned: bool = True

    model_config = {"populate_by_name": True}


class CollabSendMessageRequest(BaseModel):
    user_id: str = Field(alias="userId", min_length=1, max_length=64)
    device_id: str = Field(alias="deviceId", min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=8000)

    model_config = {"populate_by_name": True}


class CollabArtifactRequest(BaseModel):
    user_id: str = Field(alias="userId", min_length=1, max_length=64)
    device_id: str = Field(alias="deviceId", min_length=1, max_length=64)
    task_id: str = Field(alias="taskId", min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=1024)
    kind: str = Field(default="original", pattern="^(original|thumbnail)$")

    model_config = {"populate_by_name": True}


class CollabHeartbeatRequest(BaseModel):
    user_id: str = Field(alias="userId", min_length=1, max_length=64)
    device_id: str = Field(default="", alias="deviceId", max_length=64)

    model_config = {"populate_by_name": True}


async def _run_command(
    session,
    ctx: ApiKeyContext,
    *,
    user: EndUser,
    device: CollabDevice,
    kind: str,
    payload: dict,
) -> dict[str, Any]:
    row = await collab.create_command(
        session,
        api_key_id=ctx.api_key_id,
        user_id=user.id,
        device=device,
        kind=kind,
        payload=payload,
    )
    await collab.dispatch_command(session, row)
    await session.commit()
    result = await collab.wait_command_result(row.id)
    if result is not None:
        return result
    async with SessionLocal() as fresh:
        current = await fresh.get(type(row), row.id)
        if current is not None and current.status in ("done", "failed"):
            return collab.command_public(current)
    return {"commandId": row.id, "kind": kind, "status": "pending", "result": None, "error": ""}


@router.get(
    "/collab/devices",
    operation_id="openCollabListDevices",
    summary="列出当前用户的工作站设备与在线状态",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def list_collab_devices(
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    userId: str = Query(..., min_length=1, max_length=64),
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, userId)
    rows = (
        await session.execute(
            select(CollabDevice)
            .where(
                CollabDevice.api_key_id == ctx.api_key_id,
                CollabDevice.user_id == user.id,
            )
            .order_by(CollabDevice.created_at.asc())
        )
    ).scalars().all()
    return {"items": [collab.device_public(row) for row in rows]}


@router.get(
    "/collab/state",
    operation_id="openCollabGetState",
    summary="获取工作站工作区/会话快照（下发 list_state 指令）",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def get_collab_state(
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    userId: str = Query(..., min_length=1, max_length=64),
    deviceId: str = Query(..., min_length=1, max_length=64),
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, userId)
    device = await collab.get_device(
        session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=deviceId
    )
    if not collab.is_online(device.last_heartbeat_at) and not collab.hub.connected(
        user.id, deviceId
    ):
        return {"online": False, "state": device.state_json, "command": None}
    command = await _run_command(
        session, ctx, user=user, device=device, kind="list_state", payload={}
    )
    state = None
    if command.get("status") == "done" and isinstance(command.get("result"), dict):
        state = command["result"].get("state")
        if state is not None:
            device.state_json = state
            await session.commit()
    if state is None:
        state = device.state_json
    return {"online": True, "state": state, "command": command}


@router.post(
    "/collab/sessions",
    operation_id="openCollabCreateSession",
    summary="在工作站新建会话并下发执行",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def create_collab_session(
    payload: CollabCreateSessionRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, payload.user_id, create=True)
    device = await collab.get_device(
        session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=payload.device_id
    )
    return await _run_command(
        session,
        ctx,
        user=user,
        device=device,
        kind="create_session",
        payload={
            "workspaceId": payload.workspace_id.strip(),
            "goal": payload.goal.strip(),
            "title": payload.title.strip(),
            "model": payload.model.strip(),
        },
    )


@router.post(
    "/collab/sessions/{taskId}/messages",
    operation_id="openCollabSendMessage",
    summary="给工作站会话发送新消息",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def send_collab_message(
    taskId: str,
    payload: CollabSendMessageRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, payload.user_id, create=True)
    device = await collab.get_device(
        session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=payload.device_id
    )
    return await _run_command(
        session,
        ctx,
        user=user,
        device=device,
        kind="send_message",
        payload={"taskId": taskId[:64], "text": payload.text.strip()},
    )


@router.get(
    "/collab/sessions/{taskId}/history",
    operation_id="openCollabGetSessionHistory",
    summary="获取工作站会话历史摘要（用户消息/思考/工具/结果）",
    description=(
        "下发 session_history 指令并等待工作站返回本地时间线投影。"
        "只读操作，不受新建/删除/发送子权限限制；存量 Key 无需补授权该操作。"
    ),
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def get_collab_session_history(
    taskId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context_auth_only)],
    userId: str = Query(..., min_length=1, max_length=64),
    deviceId: str = Query(..., min_length=1, max_length=64),
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, userId)
    device = await collab.get_device(
        session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=deviceId
    )
    command = await _run_command(
        session,
        ctx,
        user=user,
        device=device,
        kind="session_history",
        payload={"taskId": taskId[:64]},
    )
    rows: list = []
    if command.get("status") == "failed":
        raise ServiceError(str(command.get("error") or "获取会话历史失败")[:200], 400)
    if command.get("status") == "done" and isinstance(command.get("result"), dict):
        value = command["result"].get("rows")
        if isinstance(value, list):
            rows = value
    return {"taskId": taskId, "rows": rows, "command": command}


@router.delete(
    "/collab/sessions/{taskId}",
    operation_id="openCollabDeleteSession",
    summary="删除工作站会话（不可逆，工作站执行）",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def delete_collab_session(
    taskId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    userId: str = Query(..., min_length=1, max_length=64),
    deviceId: str = Query(..., min_length=1, max_length=64),
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, userId)
    device = await collab.get_device(
        session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=deviceId
    )
    return await _run_command(
        session,
        ctx,
        user=user,
        device=device,
        kind="delete_session",
        payload={"taskId": taskId[:64]},
    )


@router.patch(
    "/collab/sessions/{taskId}",
    operation_id="openCollabRenameSession",
    summary="重命名工作站会话",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def rename_collab_session(
    taskId: str,
    payload: CollabRenameSessionRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, payload.user_id)
    device = await collab.get_device(
        session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=payload.device_id
    )
    return await _run_command(
        session,
        ctx,
        user=user,
        device=device,
        kind="rename_session",
        payload={"taskId": taskId[:64], "title": payload.title.strip()},
    )


@router.put(
    "/collab/sessions/{taskId}/pin",
    operation_id="openCollabPinSession",
    summary="置顶/取消置顶工作站会话",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def pin_collab_session(
    taskId: str,
    payload: CollabPinSessionRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, payload.user_id)
    device = await collab.get_device(
        session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=payload.device_id
    )
    return await _run_command(
        session,
        ctx,
        user=user,
        device=device,
        kind="pin_session",
        payload={"taskId": taskId[:64], "pinned": payload.pinned},
    )


@router.post(
    "/collab/sessions/{taskId}/archive",
    operation_id="openCollabArchiveSession",
    summary="归档工作站会话（从列表隐藏，工作站可恢复）",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def archive_collab_session(
    taskId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    userId: str = Query(..., min_length=1, max_length=64),
    deviceId: str = Query(..., min_length=1, max_length=64),
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, userId)
    device = await collab.get_device(
        session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=deviceId
    )
    return await _run_command(
        session,
        ctx,
        user=user,
        device=device,
        kind="archive_session",
        payload={"taskId": taskId[:64]},
    )


@router.post(
    "/collab/sessions/{taskId}/read",
    operation_id="openCollabMarkSessionRead",
    summary="标记工作站会话已读",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def mark_collab_session_read(
    taskId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    userId: str = Query(..., min_length=1, max_length=64),
    deviceId: str = Query(..., min_length=1, max_length=64),
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, userId)
    device = await collab.get_device(
        session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=deviceId
    )
    return await _run_command(
        session,
        ctx,
        user=user,
        device=device,
        kind="mark_read",
        payload={"taskId": taskId[:64]},
    )


@router.get(
    "/collab/models",
    operation_id="openCollabListModels",
    summary="获取工作站可用模型列表",
    description=(
        "下发 list_models 指令并等待工作站返回当前可用模型选项。"
        "只读操作，不受新建/删除/发送子权限限制；存量 Key 无需补授权该操作。"
    ),
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def list_collab_models(
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context_auth_only)],
    userId: str = Query(..., min_length=1, max_length=64),
    deviceId: str = Query(..., min_length=1, max_length=64),
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, userId)
    device = await collab.get_device(
        session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=deviceId
    )
    command = await _run_command(
        session,
        ctx,
        user=user,
        device=device,
        kind="list_models",
        payload={},
    )
    if command.get("status") == "failed":
        raise ServiceError(str(command.get("error") or "获取模型列表失败")[:200], 400)
    models: list = []
    if command.get("status") == "done" and isinstance(command.get("result"), dict):
        value = command["result"].get("models")
        if isinstance(value, list):
            models = value
    return {"models": models, "command": command}


@router.get(
    "/collab/commands/{commandId}",
    operation_id="openCollabGetCommand",
    summary="查询协作指令执行结果",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def get_collab_command(
    commandId: int,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    userId: str = Query(..., min_length=1, max_length=64),
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, userId)
    from app.models.collaboration import CollabCommand

    row = (
        await session.execute(
            select(CollabCommand).where(
                CollabCommand.id == commandId,
                CollabCommand.api_key_id == ctx.api_key_id,
                CollabCommand.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise ServiceError("指令不存在", 404)
    return collab.command_public(row)


@router.post(
    "/collab/artifacts/request",
    operation_id="openCollabRequestArtifact",
    summary="请求产物文件（幂等；未上传时触发工作站按需上传）",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def request_collab_artifact(
    payload: CollabArtifactRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, payload.user_id)
    device = await collab.get_device(
        session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=payload.device_id
    )
    existing = await collab.get_artifact(
        session,
        api_key_id=ctx.api_key_id,
        user_id=user.id,
        device_id=payload.device_id,
        task_id=payload.task_id,
        path=payload.path,
        kind=payload.kind,
    )
    if existing is not None and existing.status == "ready" and existing.oss_key:
        signed = sign({"key": existing.oss_key, "name": existing.name})
        return {
            "status": "ready",
            "artifact": collab.artifact_public(existing),
            "url": signed.get("url", ""),
            "expiresAt": signed.get("expires_at"),
        }
    command = await _run_command(
        session,
        ctx,
        user=user,
        device=device,
        kind="artifact_request",
        payload={"taskId": payload.task_id, "path": payload.path, "kind": payload.kind},
    )
    return {"status": command.get("status", "pending"), "command": command}


@router.post(
    "/collab/heartbeat",
    operation_id="openCollabHeartbeat",
    summary="App 在线心跳（工作站协作模式期间周期调用）",
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def collab_heartbeat(
    payload: CollabHeartbeatRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> dict[str, Any]:
    user = await _resolve_user(session, ctx, payload.user_id, create=True)
    await collab.upsert_presence(
        session,
        api_key_id=ctx.api_key_id,
        user_id=user.id,
        kind="app",
        device_id=payload.device_id.strip()[:64],
    )
    await session.commit()
    return {"ok": True}


@router.get(
    "/collab/events",
    operation_id="openCollabStreamEvents",
    summary="监听工作站执行摘要/状态/产物事件（SSE）",
    description=(
        "SSE 长连接：先按 Last-Event-ID（或 after）重放历史事件，再推送实时事件。"
        "事件 kind：summary（执行摘要）/ status / artifact（产物就绪）/ command_result。"
    ),
    openapi_extra=_COLLAB_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def stream_collab_events(
    request: Request,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    userId: str = Query(..., min_length=1, max_length=64),
    deviceId: str = Query(..., min_length=1, max_length=64),
    after: int = Query(0, ge=0),
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> SseResponse:
    if last_event_id and last_event_id.isdigit():
        after = max(after, int(last_event_id))
    async with SessionLocal() as session:
        user = await _resolve_user(session, ctx, userId)
        await collab.get_device(
            session, api_key_id=ctx.api_key_id, user_id=user.id, device_id=deviceId
        )
        user_id = user.id

    async def source():
        async with collab.subscribe_events(user_id, deviceId) as queue:
            sent: set[int] = set()
            async with SessionLocal() as session:
                rows = (
                    await session.execute(
                        select(CollabEvent)
                        .where(
                            CollabEvent.user_id == user_id,
                            CollabEvent.device_id == deviceId,
                            CollabEvent.id > after,
                        )
                        .order_by(CollabEvent.id.asc())
                        .limit(200)
                    )
                ).scalars().all()
            for row in rows:
                sent.add(row.id)
                yield sse_frame(row.kind, _event_data(row), row.id)
            while not runtime.is_draining() and not await request.is_disconnected():
                try:
                    row = await asyncio.wait_for(
                        queue.get(), timeout=settings.sse_heartbeat_seconds
                    )
                except TimeoutError:
                    yield HEARTBEAT
                    continue
                if row.id <= after or row.id in sent:
                    continue
                sent.add(row.id)
                yield sse_frame(row.kind, _event_data(row), row.id)

    async def frames():
        async for item in source():
            yield HEARTBEAT_FRAME if item is HEARTBEAT else item

    return SseResponse(
        frames(),
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _event_data(row: CollabEvent) -> dict[str, Any]:
    return {
        "id": row.id,
        "deviceId": row.device_id,
        "taskId": row.task_id,
        "kind": row.kind,
        "payload": row.payload or {},
        "createdAt": row.created_at.isoformat() + "Z" if row.created_at else None,
    }