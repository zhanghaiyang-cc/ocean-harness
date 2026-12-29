from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import func, or_, select

from app.api.deps import Principal, SessionDep, require_permission
from app.core.errors import ServiceError
from app.models.api_key import ApiKey
from app.models.device import Device
from app.models.end_user_account import EndUserAccount
from app.services import device_auth

router = APIRouter(
    prefix="/devices",
    tags=["devices"],
    dependencies=[Depends(require_permission("device:view"))],
)

ManagePrincipal = Annotated[Principal, Depends(require_permission("device:manage"))]


def _paginate(offset: int, limit: int) -> tuple[int, int]:
    return max(0, offset), max(1, min(limit, 100))


@router.get("")
async def list_devices(
    session: SessionDep,
    account: str = "",
    api_key_id: str = "",
    client: str = "",
    status: str = "",
    attestation_status: str = "",
    risk_level: str = "",
    keyword: str = "",
    offset: int = 0,
    limit: int = 20,
) -> dict:
    offset, limit = _paginate(offset, limit)
    filters = []
    if api_key_id.strip():
        filters.append(Device.api_key_id == api_key_id.strip())
    if client.strip():
        filters.append(Device.client == client.strip())
    if status.strip():
        filters.append(Device.status == status.strip())
    if attestation_status.strip():
        filters.append(Device.attestation_status == attestation_status.strip())
    if risk_level.strip():
        filters.append(Device.risk_level == risk_level.strip())
    keyword = keyword.strip()
    if keyword:
        filters.append(
            or_(
                Device.device_name.contains(keyword),
                Device.model.contains(keyword),
                Device.last_ip.contains(keyword),
                Device.user_id.contains(keyword),
                Device.app_version.contains(keyword),
            )
        )
    if account.strip():
        pattern = f"%{account.strip()}%"
        filters.append(
            Device.user_id.in_(
                select(EndUserAccount.user_id).where(
                    or_(
                        EndUserAccount.email.like(pattern),
                        EndUserAccount.nickname.like(pattern),
                    )
                )
            )
        )
    stmt = (
        select(Device)
        .where(*filters)
        .order_by(Device.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    count_stmt = select(func.count()).select_from(Device).where(*filters)
    rows = (await session.execute(stmt)).scalars().all()
    total = int((await session.execute(count_stmt)).scalar_one() or 0)
    user_ids = {row.user_id for row in rows}
    key_ids = {row.api_key_id for row in rows if row.api_key_id}
    accountsMap = {}
    if user_ids:
        accounts = (
            await session.execute(
                select(EndUserAccount).where(EndUserAccount.user_id.in_(user_ids))
            )
        ).scalars().all()
        accountsMap = {item.user_id: item for item in accounts}
    keysMap = {}
    if key_ids:
        keys = (
            await session.execute(select(ApiKey).where(ApiKey.id.in_(key_ids)))
        ).scalars().all()
        keysMap = {item.id: item for item in keys}
    items = []
    for row in rows:
        item = device_auth.device_public(row)
        account_row = accountsMap.get(row.user_id)
        item["accountEmail"] = account_row.email if account_row is not None else ""
        item["accountNickname"] = account_row.nickname if account_row is not None else ""
        key_row = keysMap.get(row.api_key_id)
        item["apiKeyName"] = key_row.name if key_row is not None else ""
        items.append(item)
    return {"items": items, "total": total}


@router.post("/{device_id}/revoke")
async def revoke_device(
    device_id: str, session: SessionDep, _principal: ManagePrincipal
) -> dict:
    device = await session.get(Device, device_id)
    if device is None:
        raise ServiceError("设备不存在", 404)
    if device.status != "revoked":
        await device_auth.revoke_device(session, device, reason="admin")
        await session.commit()
    return {"ok": True, "deviceId": device.id}
