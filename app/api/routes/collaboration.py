"""Admin: per-user workstation / app online presence for the collaboration page."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from app.api.deps import SessionDep, require_permission
from app.models.api_key import ApiKey
from app.models.collaboration import CollabDevice, CollabPresence
from app.models.end_user import EndUser
from app.services import collaboration as collab
from app.services.user_memory import public_basic_info

router = APIRouter(
    prefix="/collab",
    tags=["Collaboration"],
    dependencies=[Depends(require_permission("enduser:view"))],
)


@router.get("/presence", summary="终端协作在线状态（按用户聚合）")
async def collab_presence(
    session: SessionDep,
    keyword: str = Query("", max_length=100),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    conditions = []
    if keyword.strip():
        pattern = f"%{keyword.strip()}%"
        conditions.append(
            EndUser.external_ref.like(pattern) | EndUser.id.like(pattern)
        )
    total = int(
        (
            await session.execute(
                select(func.count(EndUser.id)).where(*conditions)
            )
        ).scalar_one()
    )
    users = (
        await session.execute(
            select(EndUser)
            .where(*conditions)
            .order_by(EndUser.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    user_ids = [user.id for user in users]
    devices: dict[str, list[CollabDevice]] = {}
    presence: dict[str, list[CollabPresence]] = {}
    if user_ids:
        device_rows = (
            await session.execute(
                select(CollabDevice).where(CollabDevice.user_id.in_(user_ids))
            )
        ).scalars().all()
        for row in device_rows:
            devices.setdefault(row.user_id, []).append(row)
        presence_rows = (
            await session.execute(
                select(CollabPresence).where(CollabPresence.user_id.in_(user_ids))
            )
        ).scalars().all()
        for row in presence_rows:
            presence.setdefault(row.user_id, []).append(row)
    key_ids = {user.api_key_id for user in users if user.api_key_id}
    key_names: dict[str, str] = {}
    if key_ids:
        rows = (
            await session.execute(select(ApiKey).where(ApiKey.id.in_(key_ids)))
        ).scalars().all()
        key_names = {row.id: row.name for row in rows}

    items = []
    for user in users:
        rows = presence.get(user.id, [])
        workstations = [
            {
                "deviceId": device.device_id,
                "name": device.name,
                "online": collab.is_online(device.last_heartbeat_at),
                "collabEnabled": device.collab_enabled,
                "lastHeartbeatAt": device.last_heartbeat_at.isoformat() + "Z"
                if device.last_heartbeat_at
                else None,
            }
            for device in devices.get(user.id, [])
        ]
        app_rows = [row for row in rows if row.kind == "app"]
        app_online = any(collab.is_online(row.last_heartbeat_at) for row in app_rows)
        app_last = max(
            (row.last_heartbeat_at for row in app_rows), default=None
        )
        info = public_basic_info(user.basic_info)
        items.append(
            {
                "userId": user.id,
                "externalRef": user.external_ref,
                "name": str(info.get("name") or "").strip(),
                "apiKeyName": key_names.get(user.api_key_id, ""),
                "workstations": workstations,
                "workstationOnline": any(item["online"] for item in workstations),
                "appOnline": app_online,
                "appLastHeartbeatAt": app_last.isoformat() + "Z" if app_last else None,
            }
        )
    return {"items": items, "total": total, "offset": offset, "limit": limit}