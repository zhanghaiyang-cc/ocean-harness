"""Workstation-side collaboration: live WS channel + on-demand artifact upload.

Identity is always server-derived (WorkstationUser): the desktop client never
self-reports its user id, so a key with multiple users stays isolated.
"""

from __future__ import annotations

import asyncio
import json
from typing import Annotated, Any
from uuid import uuid4

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Query,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from loguru import logger

from sqlalchemy import select

from app.api.deps import SessionDep
from app.api.v1.deps import WorkstationKey, WorkstationUser
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.models.base import utcnow
from app.models.collaboration import CollabDevice
from app.models.end_user import EndUser
from app.services import collaboration as collab
from app.services.account_scope import is_account_token, resolve_account_scope
from app.services.api_keys import ApiKeyService
from app.services.attachments import ALLOWED, validate_bytes
from app.services.end_user_ids import WORKSTATION_REF_PREFIX, ensure_external_user
from app.services.oss_storage import OssError, get_oss_storage, normalize_segment

router = APIRouter(tags=["Workstation"])

# Artifact types beyond chat attachments: code/docs/archives/media the agent may
# produce. Magic-byte checks still apply where attachments.validate_bytes knows them.
EXTRA_ARTIFACT_TYPES: dict[str, str] = {
    "zip": "application/zip",
    "log": "text/plain; charset=utf-8",
    "html": "text/html; charset=utf-8",
    "svg": "image/svg+xml",
    "mp4": "video/mp4",
    "mov": "video/quicktime",
    "xml": "text/xml; charset=utf-8",
    "yaml": "text/yaml; charset=utf-8",
    "yml": "text/yaml; charset=utf-8",
    "py": "text/x-python; charset=utf-8",
    "js": "text/javascript; charset=utf-8",
    "ts": "text/typescript; charset=utf-8",
    "sh": "text/x-shellscript; charset=utf-8",
}
ARTIFACT_TYPES = {ext: meta[0] for ext, meta in ALLOWED.items()} | EXTRA_ARTIFACT_TYPES


def _suffix(name: str) -> str:
    value = (name or "").strip()
    if "." not in value:
        return ""
    return value.rsplit(".", 1)[-1].lower()


def _log_ws(
    websocket: WebSocket,
    key,
    account_user_id: str | None,
    *,
    device_id: str = "",
    auth_method: str = "",
    is_api_key: bool = False,
    signed: bool = False,
) -> None:
    try:
        from app.services import api_request_log

        client = websocket.client or ("", 0)
        api_request_log.record_websocket(
            path=websocket.url.path,
            terminal="workstation",
            auth_method=auth_method or "api_key",
            ip=str(client[0] or ""),
            user_agent=websocket.headers.get("user-agent") or "",
            device_id=device_id,
            account_user_id=account_user_id or "",
            api_key_id=key.id,
            api_key_prefix=key.key_prefix,
            is_api_key=is_api_key,
            signed=signed,
        )
    except Exception:  # noqa: BLE001
        pass


async def _resolve_ws_identity(websocket: WebSocket) -> tuple[str, EndUser]:
    from app.api.open.deps import websocket_api_key, websocket_ticket
    from app.services import device_auth

    ticket = websocket_ticket(websocket)
    async with SessionLocal() as session:
        if ticket:
            ident = await device_auth.consume_ws_ticket(
                session, ticket, expected_client="workstation"
            )
            if not ident.key.workstation_enabled:
                raise ServiceError("this api key is not enabled for workstation", 403)
            if ident.user is None:
                raise ServiceError("账号不可用", 403)
            _log_ws(websocket, ident.key, ident.user.id, device_id=ident.device.id if ident.device else "", auth_method="device_token", is_api_key=False, signed=True)
            return ident.key.id, ident.user
        raw_key = websocket_api_key(websocket)
        if is_account_token(raw_key):
            raise ServiceError("账号登录请先换取 ws-ticket", 401)
        key = await ApiKeyService(session).authenticate(raw_key)
        if not key.workstation_enabled:
            raise ServiceError("this api key is not enabled for workstation", 403)
        ref = WORKSTATION_REF_PREFIX + key.key_hash[:40]
        user, created = await ensure_external_user(
            session, api_key_id=key.id, external_user_id=ref, source="workstation"
        )
        if created:
            await session.commit()
        _log_ws(websocket, key, None, auth_method="api_key", is_api_key=True)
        return key.id, user


async def _register_device(
    session, *, api_key_id: str, user_id: str, device_id: str, name: str, flags: dict
) -> CollabDevice:
    device = (
        await session.execute(
            select(CollabDevice).where(
                CollabDevice.user_id == user_id,
                CollabDevice.device_id == device_id,
            )
        )
    ).scalar_one_or_none()
    if device is None:
        device = CollabDevice(
            api_key_id=api_key_id, user_id=user_id, device_id=device_id
        )
        session.add(device)
    device.api_key_id = api_key_id
    device.name = (name or device.name or "工作站")[:128]
    device.collab_enabled = bool(flags.get("enabled", False))
    device.allow_create_session = bool(flags.get("allowCreateSession", True))
    device.allow_delete_session = bool(flags.get("allowDeleteSession", True))
    device.allow_send_task = bool(flags.get("allowSendTask", True))
    device.last_heartbeat_at = utcnow()
    await session.flush()
    await collab.upsert_presence(
        session,
        api_key_id=api_key_id,
        user_id=user_id,
        kind="workstation",
        device_id=device_id,
        name=device.name,
    )
    return device


async def _handle_ws_frame(
    websocket: WebSocket, *, api_key_id: str, user: EndUser, frame: dict
) -> None:
    kind = str(frame.get("type") or "")
    async with SessionLocal() as session:
        if kind == "register":
            device_id = str(frame.get("deviceId") or "").strip()[:64]
            if not device_id:
                await websocket.send_json({"type": "error", "error": "deviceId is required"})
                return
            await _register_device(
                session,
                api_key_id=api_key_id,
                user_id=user.id,
                device_id=device_id,
                name=str(frame.get("name") or ""),
                flags=frame.get("collaboration") or {},
            )
            await session.commit()
            hub_register(user.id, device_id, websocket)
            await websocket.send_json({"type": "registered", "deviceId": device_id})
            for row in await collab.pending_commands(session, user_id=user.id, device_id=device_id):
                await collab.dispatch_command(session, row)
            await session.commit()
            return
        device_id = str(frame.get("deviceId") or "").strip()[:64]
        if not device_id:
            return
        if kind == "heartbeat":
            device = await collab.get_device(
                session, api_key_id=api_key_id, user_id=user.id, device_id=device_id
            )
            device.last_heartbeat_at = utcnow()
            await collab.upsert_presence(
                session,
                api_key_id=api_key_id,
                user_id=user.id,
                kind="workstation",
                device_id=device_id,
                name=device.name,
            )
            await session.commit()
        elif kind == "summary":
            task_id = str(frame.get("taskId") or "")[:64]
            rows = frame.get("rows")
            if not isinstance(rows, list) or not rows:
                return
            await collab.append_event(
                session,
                api_key_id=api_key_id,
                user_id=user.id,
                device_id=device_id,
                kind="summary",
                task_id=task_id,
                payload={"seq": frame.get("seq"), "rows": rows[:200]},
            )
            await session.commit()
        elif kind == "command_result":
            command_id = int(frame.get("commandId") or 0)
            await collab.finish_command(
                session,
                user_id=user.id,
                device_id=device_id,
                command_id=command_id,
                ok=bool(frame.get("ok")),
                result=frame.get("result") if isinstance(frame.get("result"), dict) else None,
                error=str(frame.get("error") or ""),
            )
            await session.commit()
        elif kind in ("artifact_ready", "artifact_failed"):
            task_id = str(frame.get("taskId") or "")[:64]
            path = str(frame.get("path") or "")[:1024]
            art_kind = str(frame.get("kind") or "original")
            if art_kind not in ("original", "thumbnail") or not task_id or not path:
                return
            ready = kind == "artifact_ready"
            row = await collab.upsert_artifact(
                session,
                api_key_id=api_key_id,
                user_id=user.id,
                device_id=device_id,
                task_id=task_id,
                path=path,
                kind=art_kind,
                status="ready" if ready else "failed",
                name=str(frame.get("name") or ""),
                mime=str(frame.get("mime") or ""),
                size=int(frame.get("size") or 0),
                oss_key=str(frame.get("ossKey") or ""),
                error=str(frame.get("error") or ""),
            )
            await collab.append_event(
                session,
                api_key_id=api_key_id,
                user_id=user.id,
                device_id=device_id,
                kind="artifact",
                task_id=task_id,
                payload=collab.artifact_public(row),
            )
            await session.commit()


def hub_register(user_id: str, device_id: str, websocket: WebSocket) -> None:
    collab.hub.register(user_id, device_id, websocket)


@router.websocket("/workstation/collab")
async def workstation_collab_ws(websocket: WebSocket) -> None:
    try:
        api_key_id, user = await _resolve_ws_identity(websocket)
    except ServiceError as exc:
        await websocket.close(code=4403 if exc.status_code == 403 else 4401)
        return
    except Exception:  # noqa: BLE001 - invalid credentials
        await websocket.close(code=4401)
        return
    await websocket.accept()
    device_id = ""
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(frame, dict):
                continue
            if str(frame.get("type")) == "register":
                device_id = str(frame.get("deviceId") or "").strip()[:64]
            await _handle_ws_frame(
                websocket, api_key_id=api_key_id, user=user, frame=frame
            )
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001 - connection torn down
        logger.warning("[collab] ws ended: {}", str(exc)[:200])
    finally:
        if device_id:
            collab.hub.unregister(user.id, device_id, websocket)


@router.post(
    "/workstation/collab/artifacts",
    operation_id="workstationUploadCollabArtifact",
    summary="工作站上传任务产物（按需懒加载）",
)
async def upload_collab_artifact(
    session: SessionDep,
    key: WorkstationKey,
    user: WorkstationUser,
    file: Annotated[UploadFile, File()],
    deviceId: Annotated[str, Form()],
    taskId: Annotated[str, Form()],
    path: Annotated[str, Form()],
    kind: Annotated[str, Form()] = "original",
    name: Annotated[str, Form()] = "",
) -> dict[str, Any]:
    device_id = deviceId.strip()[:64]
    task_id = taskId.strip()[:64]
    file_path = path.strip()[:1024]
    if kind not in ("original", "thumbnail"):
        raise ServiceError("kind 必须是 original 或 thumbnail", 400)
    if not device_id or not task_id or not file_path:
        raise ServiceError("deviceId/taskId/path 不能为空", 400)
    await collab.get_device(
        session, api_key_id=key.id, user_id=user.id, device_id=device_id
    )
    data = await file.read()
    if not data:
        raise ServiceError("文件内容为空", 400)
    if len(data) > settings.collab_artifact_max_bytes:
        raise ServiceError("产物超过大小上限", 400)
    display_name = (name or file.filename or file_path.rsplit("/", 1)[-1]).strip()
    ext = _suffix(display_name) or _suffix(file_path)
    if ext == "jpeg":
        ext = "jpg"
    if ext not in ARTIFACT_TYPES:
        raise ServiceError(f"不支持的产物类型：{ext or '未知'}", 400)
    if ext in ALLOWED:
        validate_bytes(ext, data)
    content_type = ARTIFACT_TYPES[ext]
    safe_name = normalize_segment(display_name, label="file_name", max_len=128)
    oss_key = (
        f"{user.id}/collab/{device_id}/{task_id}/"
        f"{uuid4().hex[:8]}-{safe_name}"
    )
    try:
        storage = get_oss_storage()
        await storage.put_bytes(oss_key, data, content_type)
    except OssError as exc:
        raise ServiceError(exc.message, 503) from exc
    row = await collab.upsert_artifact(
        session,
        api_key_id=key.id,
        user_id=user.id,
        device_id=device_id,
        task_id=task_id,
        path=file_path,
        kind=kind,
        status="ready",
        name=safe_name,
        mime=content_type,
        size=len(data),
        oss_key=oss_key,
    )
    await collab.append_event(
        session,
        api_key_id=key.id,
        user_id=user.id,
        device_id=device_id,
        kind="artifact",
        task_id=task_id,
        payload=collab.artifact_public(row),
    )
    await session.commit()
    return {"ok": True, **collab.artifact_public(row)}


@router.get(
    "/workstation/collab/commands",
    operation_id="workstationPollCollabCommands",
    summary="拉取待执行协作指令（WS 断线兜底）",
)
async def poll_collab_commands(
    session: SessionDep,
    key: WorkstationKey,
    user: WorkstationUser,
    deviceId: str = Query(..., min_length=1, max_length=64),
    after: int = Query(0, ge=0),
) -> dict[str, Any]:
    rows = await collab.pending_commands(
        session, user_id=user.id, device_id=deviceId.strip(), after=after
    )
    return {
        "items": [
            {"commandId": row.id, "kind": row.kind, "payload": row.payload or {}}
            for row in rows
        ]
    }