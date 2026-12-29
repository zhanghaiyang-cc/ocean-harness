from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from sqlalchemy import func, or_, select

from app.api.deps import SessionDep, require_permission
from app.core.config import settings
from app.core.errors import ServiceError
from app.models.api_request_log import ApiRequestLog
from app.schemas import ApiRequestLogList, ApiRequestLogOut

router = APIRouter(
    prefix="/request-logs",
    tags=["request-logs"],
    dependencies=[Depends(require_permission("requestlog:view"))],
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


def _time_filters(start: str, end: str) -> list[Any]:
    filters: list[Any] = []
    if start:
        filters.append(ApiRequestLog.created_at >= _local_naive_date(_parse_day(start)))
    if end:
        filters.append(
            ApiRequestLog.created_at < _local_naive_date(_parse_day(end) + timedelta(days=1))
        )
    if start and end and _parse_day(start) > _parse_day(end):
        raise ServiceError("开始日期不能晚于结束日期", 400)
    return filters


def _paginate(offset: int, limit: int) -> tuple[int, int]:
    return max(0, offset), max(1, min(limit, 100))


@router.get("", response_model=ApiRequestLogList)
async def list_request_logs(
    session: SessionDep,
    start: str = "",
    end: str = "",
    terminal: str = "",
    auth_method: str = "",
    is_api_key: bool | None = None,
    api_key_id: str = "",
    device_id: str = "",
    account_user_id: str = "",
    status_code: int | None = None,
    min_status: int | None = None,
    max_status: int | None = None,
    model: str = "",
    path_keyword: str = "",
    keyword: str = "",
    method: str = "",
    offset: int = 0,
    limit: int = 20,
) -> ApiRequestLogList:
    offset, limit = _paginate(offset, limit)
    filters: list[Any] = _time_filters(start, end)
    if terminal.strip():
        filters.append(ApiRequestLog.terminal == terminal.strip())
    if auth_method.strip():
        filters.append(ApiRequestLog.auth_method == auth_method.strip())
    if is_api_key is not None:
        filters.append(ApiRequestLog.is_api_key.is_(is_api_key))
    if api_key_id.strip():
        filters.append(ApiRequestLog.api_key_id == api_key_id.strip())
    if device_id.strip():
        filters.append(ApiRequestLog.device_id == device_id.strip())
    if account_user_id.strip():
        filters.append(ApiRequestLog.account_user_id == account_user_id.strip())
    if status_code is not None:
        filters.append(ApiRequestLog.status_code == status_code)
    if min_status is not None:
        filters.append(ApiRequestLog.status_code >= min_status)
    if max_status is not None:
        filters.append(ApiRequestLog.status_code <= max_status)
    if model.strip():
        filters.append(ApiRequestLog.model_name.contains(model.strip()))
    if path_keyword.strip():
        filters.append(ApiRequestLog.path.contains(path_keyword.strip()))
    if method.strip():
        filters.append(ApiRequestLog.method == method.strip().upper())
    keyword = keyword.strip()
    if keyword:
        filters.append(
            or_(
                ApiRequestLog.ip.contains(keyword),
                ApiRequestLog.user_agent.contains(keyword),
                ApiRequestLog.path.contains(keyword),
                ApiRequestLog.device_id.contains(keyword),
                ApiRequestLog.api_key_prefix.contains(keyword),
                ApiRequestLog.model_name.contains(keyword),
            )
        )
    stmt = (
        select(ApiRequestLog)
        .where(*filters)
        .order_by(ApiRequestLog.created_at.desc(), ApiRequestLog.id.desc())
        .offset(offset)
        .limit(limit)
    )
    count_stmt = select(func.count()).select_from(ApiRequestLog).where(*filters)
    rows = (await session.execute(stmt)).scalars().all()
    total = int((await session.execute(count_stmt)).scalar_one() or 0)
    return ApiRequestLogList(
        items=[ApiRequestLogOut.model_validate(row) for row in rows], total=total
    )


@router.get("/filters")
async def request_log_filters(session: SessionDep) -> dict[str, list[str]]:
    async def distinct(column) -> list[str]:
        rows = (
            await session.execute(
                select(column).where(column.isnot(None), column != "").distinct().limit(100)
            )
        ).scalars().all()
        return sorted(str(item) for item in rows)

    return {
        "terminals": await distinct(ApiRequestLog.terminal),
        "authMethods": await distinct(ApiRequestLog.auth_method),
        "models": await distinct(ApiRequestLog.model_name),
    }
