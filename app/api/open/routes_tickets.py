"""抢票开放 API：模板邮件（API 一）与任务卡片消息插入（API 二）。"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict

from app.api.deps import SessionDep
from app.api.open.deps import ApiKeyContext, get_api_key_context
from app.core.config import settings
from app.services import email_audit

ERROR_RESPONSES = {
    400: {"description": "请求参数错误"},
    401: {"description": "API Key 缺失、无效或已吊销"},
    403: {"description": "接口未授权"},
    404: {"description": "会话不存在"},
    502: {"description": "邮件发送失败"},
    503: {"description": "邮件或密钥配置缺失"},
}


class _TicketRoute(APIRoute):
    """本路由专用：请求体校验失败统一 400 INVALID_PARAMS（不改全局 422 语义）。"""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await original(request)
            except RequestValidationError as exc:
                errors = exc.errors()
                first = errors[0] if errors else {}
                loc = ".".join(
                    str(item)
                    for item in first.get("loc", ())
                    if item not in ("body", "query", "path")
                )
                message = first.get("msg", "invalid request")
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "INVALID_PARAMS",
                        "detail": f"{loc}: {message}" if loc else message,
                    },
                )

        return handler


router = APIRouter(tags=["Ticket"], route_class=_TicketRoute)


class TicketEmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template: str
    params: dict[str, Any]
    user_id: str


@router.post(
    "/tickets/email",
    operation_id="openSendTicketEmail",
    summary="发送抢票模板邮件（按用户基本信息中的邮箱）",
    description=(
        "仅接受内置模板与参数：ticket_payment_reminder（抢票成功付款提醒）、"
        "ticket_login_expired（登录态异常预警）、ticket_grab_failed（抢票失败提醒）。"
        "收件人按 user_id 对应用户基本信息中的 email 字段解析；未提供邮箱返回 400 EMAIL_NOT_SET。"
        "不接受自由正文或收件人字段。每次进入发送流程的调用都会写入邮件审计。"
    ),
    responses=ERROR_RESPONSES,
)
async def send_ticket_email(
    payload: TicketEmailRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
):
    if payload.template not in email_audit.TICKET_TEMPLATE_SUBJECTS:
        return JSONResponse(
            status_code=400,
            content={"error": "INVALID_TEMPLATE", "detail": f"unknown template: {payload.template}"},
        )
    try:
        email_audit.render_ticket_template(payload.template, payload.params)
    except ValueError as exc:
        return JSONResponse(
            status_code=400, content={"error": "INVALID_PARAMS", "detail": str(exc)}
        )
    from app.services.account_scope import find_request_user

    user = await find_request_user(session, ctx, payload.user_id)
    if user is None:
        return JSONResponse(
            status_code=404,
            content={"error": "USER_NOT_FOUND", "detail": f"unknown user_id: {payload.user_id}"},
        )
    recipient = str((user.basic_info or {}).get("email") or "").strip()
    if not recipient:
        return JSONResponse(
            status_code=400,
            content={"error": "EMAIL_NOT_SET", "detail": "用户基本信息中没有邮箱，请先提供邮箱"},
        )
    sender = settings.smtp_from or settings.smtp_username
    if not settings.smtp_host or not sender:
        return JSONResponse(status_code=503, content={"error": "SMTP_NOT_CONFIGURED"})
    audit, ok, _error = await email_audit.send_template_email(
        session,
        template=payload.template,
        params=payload.params,
        recipient=recipient,
        source="manual",
        triggered_by=str(ctx.api_key_id),
    )
    if ok:
        return {"audit_id": audit.id, "status": "success"}
    return JSONResponse(
        status_code=502, content={"error": "SEND_FAILED", "audit_id": audit.id}
    )

# ---------------- API 二：插入任务卡片消息（T6） ----------------


class InsertMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: dict[str, Any]
    tool_name: str = "railway_ticket_task_generator"
    role: str | None = None
    content_type: str | None = None


def _parse_card_content(raw: str) -> dict | None:
    import json

    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


@router.post(
    "/sessions/{session_id}/messages",
    operation_id="openInsertSessionMessage",
    summary="向会话插入抢票任务确认卡片或执行结果",
    description=(
        "插入 stage=confirmed 的抢票任务卡片或 stage=result 的执行结果消息"
        "（role/content_type 服务端强制 tool/json）。"
        "confirmed 的 parent_message_id 必须指向同会话内同 batch_id 的 generated 卡片；"
        "result 的 parent_message_id 必须指向同 batch_id 的 confirmed 卡片。"
        "同 batch_id+stage+parent 的重复插入幂等返回既有 message_id。"
        "手机号/身份证中间段服务端加密落库。会话不属于当前 API Key 时统一 404。"
    ),
    responses=ERROR_RESPONSES,
)
async def insert_session_message(
    session_id: str,
    payload: InsertMessageRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
):
    import json

    from sqlalchemy import select

    from app.models.session import Message
    from app.services import vault as vault_service
    from app.services.sessions import SessionRepository
    from app.services.ticket_card import validate_card

    if payload.role is not None and payload.role != "tool":
        return JSONResponse(status_code=400, content={"error": "INVALID_ROLE"})
    if payload.content_type is not None and payload.content_type != "json":
        return JSONResponse(status_code=400, content={"error": "INVALID_CONTENT_TYPE"})

    repo = SessionRepository(session)
    chat_session = await repo.get_owned(
        session_id, ctx.api_key_id, user_id=ctx.account_user_id
    )

    card = payload.content
    reasons = validate_card(card)
    if reasons:
        return JSONResponse(
            status_code=400, content={"error": "INVALID_CARD", "reasons": reasons}
        )

    if card.get("stage") in {"confirmed", "result"}:
        parent_id = card.get("parent_message_id")
        parent = None
        if isinstance(parent_id, int):
            parent = (
                await session.execute(
                    select(Message).where(
                        Message.id == parent_id, Message.session_id == session_id
                    )
                )
            ).scalar_one_or_none()
        parent_card = (
            _parse_card_content(parent.content)
            if parent is not None and parent.role == "tool" and parent.content_type == "json"
            else None
        )
        required_parent_stage = "generated" if card.get("stage") == "confirmed" else "confirmed"
        if (
            parent_card is None
            or parent_card.get("type") != "抢票"
            or parent_card.get("stage") != required_parent_stage
            or parent_card.get("batch_id") != card.get("batch_id")
        ):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "PARENT_NOT_IN_SESSION",
                    "detail": (
                        "parent_message_id 必须指向同会话内同 batch_id 的 "
                        f"{required_parent_stage} 抢票卡片"
                    ),
                },
            )
        recent = (
            await session.execute(
                select(Message)
                .where(
                    Message.session_id == session_id,
                    Message.role == "tool",
                    Message.content_type == "json",
                )
                .order_by(Message.id.desc())
                .limit(200)
            )
        ).scalars().all()
        for row in recent:
            existing = _parse_card_content(row.content)
            if (
                existing is not None
                and existing.get("batch_id") == card.get("batch_id")
                and existing.get("stage") == card.get("stage")
                and existing.get("parent_message_id") == parent_id
            ):
                return {"message_id": row.id}

    try:
        encrypted = await vault_service.tokenize_card(
            session,
            card,
            owner_id=chat_session.user_id,
            api_key_id=ctx.api_key_id,
        )
    except vault_service.VaultKeyMissing:
        return JSONResponse(status_code=503, content={"error": "FIELD_KEY_MISSING"})

    message = await repo.append_message(
        session_id,
        "tool",
        json.dumps(encrypted, ensure_ascii=False),
        content_type="json",
        tool_name=payload.tool_name,
    )
    await session.commit()
    if card.get("stage") in {"confirmed", "result"}:
        try:
            from app.services.session_state import sync_ticket_state

            await sync_ticket_state(session_id, card, message.id)
        except Exception as exc:  # noqa: BLE001 - 状态同步失败不影响存证
            import logging

            logging.getLogger(__name__).warning(
                "ticket state sync failed session=%s err=%s", session_id, str(exc)[:200]
            )
    return {"message_id": message.id}
