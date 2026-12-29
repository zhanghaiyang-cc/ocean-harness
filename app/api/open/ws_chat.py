from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from loguru import logger
from pydantic import ValidationError

from app.api.open.deps import authenticate_websocket
from app.api.open.events import WS_DOC, public_done, public_event, public_run
from app.api.open.schemas import OpenAgentChatRequest
from app.api.open.ws_docs import ws_doc
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.services import chat_runs
from app.services.account_scope import ensure_request_user
from app.services.api_keys import enforce_daily_token_limit
from app.services.chat import ChatService
from app.services.sessions import SessionRepository

router = APIRouter(tags=["Agent"])

_active_turns = 0


def active_turns() -> int:
    return _active_turns


def _validation_detail(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return "invalid request"
    first = errors[0]
    loc = ".".join(
        str(item) for item in first.get("loc", ()) if item not in ("body", "query", "path")
    )
    message = first.get("msg", "invalid request")
    return f"{loc}: {message}" if loc else message


def _frame(event: str, data: dict[str, Any], request_id: str, turn_id: str = "") -> dict:
    payload: dict[str, Any] = {"event": event, "data": data, "requestId": request_id}
    if turn_id:
        payload["turnId"] = turn_id
    return payload


async def _handle_turn(
    websocket: WebSocket,
    raw: dict[str, Any],
    state: dict[str, Any],
    out_queue: asyncio.Queue,
) -> None:
    global _active_turns
    request_id = str(raw.get("requestId") or "")
    turn_id = uuid.uuid4().hex

    def put(event: str, data: dict[str, Any]) -> None:
        out_queue.put_nowait(_frame(event, data, request_id, turn_id))

    try:
        payload = OpenAgentChatRequest.model_validate(raw)
    except ValidationError as exc:
        put("error", {"message": _validation_detail(exc), "status": 400})
        return

    _active_turns += 1
    try:
        ctx = await authenticate_websocket(websocket, "openChatWebSocket")
        ctx.require_agent(payload.agent_id)
        ctx.require_role(payload.agent_id, payload.role_id)
        if payload.reasoning_level is not None:
            ctx.require_reasoning_control()
        session_id = payload.session_id or str(state.get("session_id") or "")

        async with SessionLocal() as session:
            await enforce_daily_token_limit(session, ctx.api_key_id)
            end_user = await ensure_request_user(session, ctx, payload.user_id)
            if session_id:
                await SessionRepository(session).get_owned(
                    session_id, ctx.api_key_id, user_id=ctx.account_user_id
                )

        prepared = await chat_runs.start_run(
            ChatService,
            chat_runs.RunParams(
                agent_id=payload.agent_id,
                message=payload.message,
                scenario_id=payload.role_id,
                session_id=session_id,
                user_id=end_user.id,
                external_user_id=payload.user_id,
                api_key_id=ctx.api_key_id,
                reasoning_level=payload.reasoning_level or "",
                enterprise_id=payload.enterprise_id or "",
            ),
        )
        state["session_id"] = prepared.session_id
        state["run_id"] = prepared.run_public_id

        async for _seq, event, data in chat_runs.subscribe(prepared.run_public_id, 0):
            if event == "done":
                put("done", public_done(data, payload.user_id))
                continue
            mapped = public_event(event, data) if event != "run" else public_run(
                data, payload.user_id
            )
            if mapped is not None:
                put(event, mapped)
    except ServiceError as exc:
        put("error", {"message": exc.message, "status": exc.status_code})
    except Exception:  # noqa: BLE001 - keep the connection alive after a failed turn
        logger.exception("[open-api] ws chat turn failed")
        put("error", {"message": "internal error", "status": 500})
    finally:
        _active_turns = max(0, _active_turns - 1)
        state["turn_task"] = None
        state["run_id"] = ""


async def run_chat_websocket(websocket: WebSocket) -> None:
    try:
        ctx = await authenticate_websocket(websocket, "openChatWebSocket")
    except ServiceError as exc:
        await websocket.close(code=1008, reason=exc.message[:120])
        return
    try:
        from app.services import api_request_log

        client = websocket.client or ("", 0)
        api_request_log.record_websocket(
            path=websocket.url.path,
            terminal=ctx.terminal or "open-api",
            auth_method=ctx.auth_method or "api_key",
            ip=str(client[0] or ""),
            user_agent=websocket.headers.get("user-agent") or "",
            device_id=ctx.device_id,
            account_user_id=ctx.account_user_id,
            api_key_id=ctx.api_key_id,
            is_api_key=ctx.auth_method == "api_key",
            signed=bool(ctx.device_id),
        )
    except Exception:  # noqa: BLE001 - logging must never block websocket setup
        pass

    await websocket.accept()
    out_queue: asyncio.Queue = asyncio.Queue()
    state: dict[str, Any] = {"session_id": "", "turn_task": None}

    async def sender() -> None:
        while True:
            item = await out_queue.get()
            if item is None:
                return
            await websocket.send_json(item)

    async def reader() -> None:
        while True:
            try:
                raw = await websocket.receive_json()
            except WebSocketDisconnect:
                return
            except (ValueError, TypeError):
                out_queue.put_nowait(
                    _frame(
                        "error",
                        {"message": "frame must be a JSON object", "status": 400},
                        "",
                    )
                )
                continue
            if not isinstance(raw, dict):
                out_queue.put_nowait(
                    _frame(
                        "error",
                        {"message": "frame must be a JSON object", "status": 400},
                        "",
                    )
                )
                continue

            frame_type = str(raw.get("type") or "chat")
            request_id = str(raw.get("requestId") or "")
            if frame_type == "ping":
                out_queue.put_nowait(
                    _frame("pong", {"ts": int(time.time())}, request_id)
                )
                continue
            if frame_type != "chat":
                out_queue.put_nowait(
                    _frame(
                        "error",
                        {"message": "unknown frame type", "status": 400},
                        request_id,
                    )
                )
                continue

            turn_task = state.get("turn_task")
            if isinstance(turn_task, asyncio.Task) and not turn_task.done():
                out_queue.put_nowait(
                    _frame(
                        "error",
                        {
                            "message": "previous turn is still running",
                            "status": 409,
                        },
                        request_id,
                    )
                )
                continue
            state["turn_task"] = asyncio.create_task(
                _handle_turn(websocket, raw, state, out_queue)
            )

    sender_task = asyncio.create_task(sender())
    reader_task = asyncio.create_task(reader())
    out_queue.put_nowait(
        _frame("ready", {"operationId": "openChatWebSocket"}, "")
    )

    try:
        done, pending = await asyncio.wait(
            {sender_task, reader_task}, return_when=asyncio.FIRST_COMPLETED
        )
        turn_task = state.get("turn_task")
        turn_run_id = str(state.get("run_id") or "")
        for task in pending:
            task.cancel()
        if isinstance(turn_task, asyncio.Task):
            turn_task.cancel()
        await asyncio.gather(
            *pending,
            *([turn_task] if isinstance(turn_task, asyncio.Task) else []),
            return_exceptions=True,
        )
        if turn_run_id:
            try:
                await chat_runs.cancel(turn_run_id)
            except Exception:  # noqa: BLE001 - socket is already closing
                logger.warning("[open-api] cancel run {} failed", turn_run_id)
        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, WebSocketDisconnect):
                logger.warning("[open-api] ws task ended: {}", str(exc)[:200])
    finally:
        out_queue.put_nowait(None)


@router.websocket("/agent/chat/ws", name="openChatWebSocket")
@ws_doc(**WS_DOC)
async def agent_chat_ws(websocket: WebSocket) -> None:
    await run_chat_websocket(websocket)