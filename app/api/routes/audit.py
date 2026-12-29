from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from sqlalchemy import func, select

from app.api.deps import SessionDep, require_permission
from app.core.config import settings
from app.core.errors import ServiceError
from app.models.audit import AdminAuditLog, AdminLoginLog, AdminRequestLog
from app.schemas import (
    AuditLogList,
    AuditLogOut,
    LoginLogList,
    LoginLogOut,
    RequestLogList,
    RequestLogOut,
)

router = APIRouter(
    prefix="/audit",
    tags=["audit"],
    dependencies=[Depends(require_permission("audit:view"))],
)


def _parse_day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ServiceError("日期格式应为 YYYY-MM-DD", 400) from exc


def _local_naive_date(day: date) -> datetime:
    tz = ZoneInfo(settings.usage_timezone)
    return (
        datetime.combine(day, datetime.min.time(), tzinfo=tz)
        .astimezone(ZoneInfo("UTC"))
        .replace(tzinfo=None)
    )


def _time_filters(model: Any, start: str, end: str) -> list[Any]:
    filters: list[Any] = []
    if start:
        start_day = _parse_day(start)
        filters.append(model.created_at >= _local_naive_date(start_day))
    if end:
        end_day = _parse_day(end)
        filters.append(model.created_at < _local_naive_date(end_day + timedelta(days=1)))
    if start and end:
        if _parse_day(start) > _parse_day(end):
            raise ServiceError("开始日期不能晚于结束日期", 400)
    return filters


def _paginate(offset: int, limit: int) -> tuple[int, int]:
    return max(0, offset), max(1, min(limit, 100))


@router.get("/login", response_model=LoginLogList)
async def list_login_logs(
    session: SessionDep,
    keyword: str = "",
    start: str = "",
    end: str = "",
    success: bool | None = None,
    offset: int = 0,
    limit: int = 20,
) -> LoginLogList:
    offset, limit = _paginate(offset, limit)
    filters = _time_filters(AdminLoginLog, start, end)
    if keyword:
        filters.append(AdminLoginLog.username.contains(keyword))
    if success is not None:
        filters.append(AdminLoginLog.success.is_(success))
    stmt = (
        select(AdminLoginLog)
        .where(*filters)
        .order_by(AdminLoginLog.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    count_stmt = select(func.count()).select_from(AdminLoginLog).where(*filters)
    items = (await session.execute(stmt)).scalars().all()
    total = int((await session.execute(count_stmt)).scalar_one() or 0)
    return LoginLogList(
        items=[LoginLogOut.model_validate(item) for item in items], total=total
    )


@router.get("/requests", response_model=RequestLogList)
async def list_request_logs(
    session: SessionDep,
    actor: str = "",
    method: str = "",
    start: str = "",
    end: str = "",
    offset: int = 0,
    limit: int = 20,
) -> RequestLogList:
    offset, limit = _paginate(offset, limit)
    filters = _time_filters(AdminRequestLog, start, end)
    if actor:
        filters.append(AdminRequestLog.actor == actor)
    if method:
        filters.append(AdminRequestLog.method == method)
    stmt = (
        select(AdminRequestLog)
        .where(*filters)
        .order_by(AdminRequestLog.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    count_stmt = select(func.count()).select_from(AdminRequestLog).where(*filters)
    items = (await session.execute(stmt)).scalars().all()
    total = int((await session.execute(count_stmt)).scalar_one() or 0)
    return RequestLogList(
        items=[RequestLogOut.model_validate(item) for item in items], total=total
    )


@router.get("/changes", response_model=AuditLogList)
async def list_changes(
    session: SessionDep,
    resource_type: str = "",
    action: str = "",
    actor: str = "",
    resource_id: str = "",
    start: str = "",
    end: str = "",
    offset: int = 0,
    limit: int = 20,
) -> AuditLogList:
    offset, limit = _paginate(offset, limit)
    filters = _time_filters(AdminAuditLog, start, end)
    if resource_type:
        filters.append(AdminAuditLog.resource_type == resource_type)
    if action:
        filters.append(AdminAuditLog.action == action)
    if actor:
        filters.append(AdminAuditLog.actor == actor)
    if resource_id:
        filters.append(AdminAuditLog.resource_id == resource_id)
    stmt = (
        select(AdminAuditLog)
        .where(*filters)
        .order_by(AdminAuditLog.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    count_stmt = select(func.count()).select_from(AdminAuditLog).where(*filters)
    items = (await session.execute(stmt)).scalars().all()
    total = int((await session.execute(count_stmt)).scalar_one() or 0)
    return AuditLogList(
        items=[AuditLogOut.model_validate(item) for item in items], total=total
    )
