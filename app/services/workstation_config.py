"""Workstation config snapshot: read, shallow-validate and save with optimistic locking.

The snapshot is an opaque set of JSON sections owned by the desktop client; the
backend only enforces the top-level section whitelist, section shapes and a size
cap so the copy stays bounded and future client additions cannot collide with
server-side fields by accident.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.models.base import utcnow
from app.models.workstation_config import WorkstationConfig

MAX_CONFIG_BYTES = 512 * 1024

SECTION_TYPES: dict[str, type] = {
    "pluginFavorites": list,
    "schedules": list,
    "skills": list,
    "mcpTools": dict,
    "knowledgeBases": list,
}


def validate_config(config: Any) -> None:
    if not isinstance(config, dict):
        raise ServiceError("config 必须为对象", 400)
    unknown = set(config) - set(SECTION_TYPES)
    if unknown:
        raise ServiceError("config 包含未知分区", 400)
    for key, value in config.items():
        if not isinstance(value, SECTION_TYPES[key]):
            raise ServiceError(f"config 分区类型无效：{key}", 400)
    size = len(json.dumps(config, ensure_ascii=False).encode("utf-8"))
    if size > MAX_CONFIG_BYTES:
        raise ServiceError("config 过大", 400)


async def get_config(session: AsyncSession, user_id: str) -> WorkstationConfig | None:
    return (
        await session.execute(
            select(WorkstationConfig).where(WorkstationConfig.user_id == user_id)
        )
    ).scalar_one_or_none()


async def save_config(
    session: AsyncSession,
    *,
    user_id: str,
    api_key_id: str,
    base_revision: int,
    schema_version: int,
    config: dict[str, Any],
    device_id: str = "",
    device_name: str = "",
    client_version: str = "",
) -> WorkstationConfig:
    validate_config(config)
    if schema_version < 1:
        raise ServiceError("schemaVersion 无效", 400)

    row = await get_config(session, user_id)
    if row is None:
        if base_revision != 0:
            raise ServiceError("配置版本冲突，请重新拉取", 409)
        row = WorkstationConfig(
            user_id=user_id,
            api_key_id=api_key_id,
            schema_version=schema_version,
            revision=1,
            config=config,
            device_id=device_id,
            device_name=device_name,
            client_version=client_version,
        )
        session.add(row)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise ServiceError("配置版本冲突，请重新拉取", 409) from None
        await session.refresh(row)
        return row

    if schema_version < row.schema_version:
        raise ServiceError("工作台版本过低，请升级后再同步", 409)
    if base_revision != row.revision:
        raise ServiceError("配置版本冲突，请重新拉取", 409)

    now = utcnow()
    result = await session.execute(
        update(WorkstationConfig)
        .where(
            WorkstationConfig.user_id == user_id,
            WorkstationConfig.revision == base_revision,
        )
        .values(
            revision=WorkstationConfig.revision + 1,
            schema_version=schema_version,
            config=config,
            api_key_id=api_key_id,
            device_id=device_id,
            device_name=device_name,
            client_version=client_version,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await session.rollback()
        raise ServiceError("配置版本冲突，请重新拉取", 409)
    await session.commit()
    session.expire_all()
    saved = await get_config(session, user_id)
    if saved is None:  # pragma: no cover - the row cannot vanish between update and select
        raise ServiceError("配置版本冲突，请重新拉取", 409)
    return saved
