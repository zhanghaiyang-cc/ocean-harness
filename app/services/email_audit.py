"""邮件审计记录与模板邮件发送服务（oh_email_audit）。"""

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.base import utcnow
from app.models.email_audit import EmailAudit

_TEMPLATE_IDS = {
    "ticket_payment_reminder",
    "ticket_login_expired",
    "ticket_grab_failed",
    "budget_alert",
    "scheduled_task_result",
    "test",
}
_SOURCES = {"system", "manual"}
_MARK_STATUSES = {"success", "failed", "skipped"}


async def record(
    db: AsyncSession,
    *,
    sender: str,
    recipient: str,
    subject: str,
    body: str,
    template_id: str | None,
    source: str,
    triggered_by: str | None,
) -> EmailAudit:
    for name, value in (("sender", sender), ("recipient", recipient), ("subject", subject), ("body", body)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"email audit {name} must be a non-empty string")
    if template_id is not None and template_id not in _TEMPLATE_IDS:
        raise ValueError(f"unknown template_id: {template_id}")
    if source not in _SOURCES:
        raise ValueError(f"unknown source: {source}")
    row = EmailAudit(
        sender=sender,
        recipient=recipient,
        subject=subject,
        body=body,
        template_id=template_id,
        source=source,
        triggered_by=triggered_by,
        status="pending",
    )
    db.add(row)
    await db.flush()
    return row


async def mark(
    db: AsyncSession, audit_id: int, status: str, error: str | None = None
) -> EmailAudit | None:
    if status not in _MARK_STATUSES:
        raise ValueError(f"unknown audit status: {status}")
    row = (await db.execute(select(EmailAudit).where(EmailAudit.id == audit_id))).scalar_one_or_none()
    if row is None:
        return None
    row.status = status
    row.error = error
    if status == "success":
        row.sent_at = utcnow()
    await db.flush()
    return row

# ---------------- 抢票模板邮件（T5） ----------------

TICKET_TEMPLATE_SUBJECTS = {
    "ticket_payment_reminder": "抢票成功，请尽快付款",
    "ticket_login_expired": "抢票任务登录态异常",
    "ticket_grab_failed": "抢票失败提醒",
}

_PAYMENT_BODY = (
    "您的抢票任务已成功锁定订单。\n"
    "订单号：{order_no}\n"
    "车次：{train_code}\n"
    "乘车日期：{travel_date}\n"
    "席别：{seat}\n"
    "乘车人：{passengers}\n"
    "支付截止时间：{pay_deadline}\n"
    "请在 12306 App 或官网完成支付，逾期订单自动取消。"
)
_LOGIN_BODY = (
    "您的抢票任务检测到登录态异常。\n"
    "12306 账号：{account}\n"
    "任务摘要：{task_summary}\n"
    "发现时间：{detected_at}\n"
    "请打开海驭 App 任务页重新扫码登录，以免错过开售。"
)
_FAILED_BODY = (
    "您的抢票任务未能抢到车票。\n"
    "乘车日期：{travel_date}\n"
    "车次：{train_code}\n"
    "失败原因：{reason}\n"
    "失败时间：{failed_at}\n"
    "请打开 12306 App 查看余票或手动候补。"
)


def render_ticket_template(template: str, params: dict) -> tuple[str, str]:
    """渲染抢票模板；参数缺失/非法抛 ValueError（原因逐条）。"""
    if template not in TICKET_TEMPLATE_SUBJECTS:
        raise ValueError(f"unknown template: {template}")
    if not isinstance(params, dict):
        raise ValueError("params 必须为对象")
    reasons: list[str] = []
    if template == "ticket_payment_reminder":
        values: dict[str, str] = {}
        for key in ("order_no", "train_code", "travel_date", "seat", "pay_deadline"):
            value = params.get(key)
            if not isinstance(value, str) or not value.strip():
                reasons.append(f"{key} 必须为非空字符串")
            else:
                values[key] = value
        passengers = params.get("passengers")
        if (
            not isinstance(passengers, list)
            or not passengers
            or any(not isinstance(item, str) or not item.strip() for item in passengers)
        ):
            reasons.append("passengers 必须为非空字符串数组（至少 1 人）")
        else:
            values["passengers"] = ",".join(passengers)
        if reasons:
            raise ValueError("；".join(reasons))
        return TICKET_TEMPLATE_SUBJECTS[template], _PAYMENT_BODY.format(**values)
    if template == "ticket_grab_failed":
        values = {}
        for key in ("travel_date", "train_code", "reason", "failed_at"):
            value = params.get(key)
            if not isinstance(value, str) or not value.strip():
                reasons.append(f"{key} 必须为非空字符串")
            else:
                values[key] = value
        if reasons:
            raise ValueError("；".join(reasons))
        return TICKET_TEMPLATE_SUBJECTS[template], _FAILED_BODY.format(**values)
    values = {}
    for key in ("account", "task_summary", "detected_at"):
        value = params.get(key)
        if not isinstance(value, str) or not value.strip():
            reasons.append(f"{key} 必须为非空字符串")
        else:
            values[key] = value
    if reasons:
        raise ValueError("；".join(reasons))
    return TICKET_TEMPLATE_SUBJECTS[template], _LOGIN_BODY.format(**values)


async def send_template_email(
    db: AsyncSession,
    *,
    template: str,
    params: dict,
    recipient: str,
    source: str,
    triggered_by: str | None,
) -> tuple[EmailAudit, bool, str]:
    """record → 发送 → mark；审计异常隔离，不阻断发送。调用方须先完成 503 配置拦截。"""
    from loguru import logger

    from app.core.config import settings
    from app.services import usage_alerts

    subject, body = render_ticket_template(template, params)
    sender = settings.smtp_from or settings.smtp_username
    recipient = recipient.strip()
    audit: EmailAudit | None = None
    try:
        audit = await record(
            db,
            sender=sender,
            recipient=recipient,
            subject=subject,
            body=body,
            template_id=template,
            source=source,
            triggered_by=triggered_by,
        )
        await db.commit()
    except Exception as exc:  # noqa: BLE001 - audit must never block sending
        logger.warning("[email_audit] record failed err={}", str(exc)[:160])
    snapshot = {"recipients": recipient}
    ok, error = await asyncio.to_thread(usage_alerts._smtp_send, snapshot, subject=subject, body=body)
    try:
        if audit is not None:
            if ok:
                await mark(db, audit.id, "success")
            elif error in {"smtp not configured", "no recipients", "smtp sender is not configured"}:
                await mark(db, audit.id, "skipped")
            else:
                await mark(db, audit.id, "failed", error=error)
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - audit must never block sending
        logger.warning("[email_audit] mark failed err={}", str(exc)[:160])
    if audit is None:
        raise RuntimeError("email audit record failed; cannot report audit_id")
    return audit, ok, error
