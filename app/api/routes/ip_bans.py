from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import func, or_, select

from app.api.deps import Principal, SessionDep, require_permission
from app.core.errors import ServiceError
from app.models.base import utcnow
from app.models.ip_ban import IpBan
from app.schemas import IpBanCreate, IpBanDurationUpdate, IpBanList, IpBanOut
from app.services import ip_guard

router = APIRouter(
    prefix="/ip-bans",
    tags=["ip-bans"],
    dependencies=[Depends(require_permission("ipban:view"))],
)

ManagePrincipal = Annotated[Principal, Depends(require_permission("ipban:manage"))]


def _paginate(offset: int, limit: int) -> tuple[int, int]:
    return max(0, offset), max(1, min(limit, 100))


def _out(row: IpBan, now: datetime | None = None) -> IpBanOut:
    item = IpBanOut.model_validate(row)
    item.remaining_seconds = ip_guard.remaining_seconds_for(row, now or utcnow())
    return item


@router.get("/active", response_model=IpBanList)
async def list_active_bans(
    session: SessionDep,
    keyword: str = "",
    source: str = "",
    offset: int = 0,
    limit: int = 20,
) -> IpBanList:
    offset, limit = _paginate(offset, limit)
    now = utcnow()
    filters: list = list(ip_guard.active_filters(now))
    keyword = keyword.strip()
    if keyword:
        filters.append(
            or_(IpBan.ip.contains(keyword), IpBan.reason.contains(keyword))
        )
    if source in (ip_guard.SOURCE_AUTO, ip_guard.SOURCE_MANUAL):
        filters.append(IpBan.source == source)
    stmt = (
        select(IpBan)
        .where(*filters)
        .order_by(IpBan.banned_at.desc(), IpBan.id.desc())
        .offset(offset)
        .limit(limit)
    )
    count_stmt = select(func.count()).select_from(IpBan).where(*filters)
    rows = (await session.execute(stmt)).scalars().all()
    total = int((await session.execute(count_stmt)).scalar_one() or 0)
    return IpBanList(items=[_out(row, now) for row in rows], total=total)


@router.get("/records", response_model=IpBanList)
async def list_ban_records(
    session: SessionDep,
    keyword: str = "",
    source: str = "",
    offset: int = 0,
    limit: int = 20,
) -> IpBanList:
    offset, limit = _paginate(offset, limit)
    now = utcnow()
    filters: list = []
    keyword = keyword.strip()
    if keyword:
        filters.append(
            or_(IpBan.ip.contains(keyword), IpBan.reason.contains(keyword))
        )
    if source in (ip_guard.SOURCE_AUTO, ip_guard.SOURCE_MANUAL):
        filters.append(IpBan.source == source)
    stmt = (
        select(IpBan)
        .where(*filters)
        .order_by(IpBan.banned_at.desc(), IpBan.id.desc())
        .offset(offset)
        .limit(limit)
    )
    count_stmt = select(func.count()).select_from(IpBan).where(*filters)
    rows = (await session.execute(stmt)).scalars().all()
    total = int((await session.execute(count_stmt)).scalar_one() or 0)
    return IpBanList(items=[_out(row, now) for row in rows], total=total)


@router.post("", response_model=IpBanOut)
async def create_ip_ban(
    payload: IpBanCreate,
    session: SessionDep,
    principal: ManagePrincipal,
) -> IpBanOut:
    row = await ip_guard.create_manual_ban(
        session,
        ip=payload.ip,
        duration_seconds=payload.duration_seconds,
        reason=payload.reason,
        created_by=principal.user.username,
    )
    await session.commit()
    await session.refresh(row)
    ip_guard.invalidate_active_cache()
    return _out(row)


@router.patch("/{ban_id}", response_model=IpBanOut)
async def update_ip_ban_duration(
    ban_id: int,
    payload: IpBanDurationUpdate,
    session: SessionDep,
    principal: ManagePrincipal,
) -> IpBanOut:
    row = await session.get(IpBan, ban_id)
    if row is None:
        raise ServiceError("封禁记录不存在", 404)
    await ip_guard.update_ban_duration(session, row, payload.duration_seconds)
    await session.commit()
    await session.refresh(row)
    ip_guard.invalidate_active_cache()
    return _out(row)


@router.post("/{ban_id}/release", response_model=IpBanOut)
async def release_ip_ban(
    ban_id: int,
    session: SessionDep,
    principal: ManagePrincipal,
) -> IpBanOut:
    row = await session.get(IpBan, ban_id)
    if row is None:
        raise ServiceError("封禁记录不存在", 404)
    await ip_guard.release_ban(session, row, principal.user.username)
    await session.commit()
    await session.refresh(row)
    ip_guard.invalidate_active_cache()
    return _out(row)
