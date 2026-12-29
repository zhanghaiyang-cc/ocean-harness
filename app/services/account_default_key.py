from __future__ import annotations

from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ServiceError
from app.models.api_key import ApiKey
from app.models.base import utcnow
from app.models.system_setting import SystemSetting

SETTING_KEY = "account_default_api_key_id"


async def db_default_key(session: AsyncSession) -> ApiKey | None:
    row = await session.get(SystemSetting, SETTING_KEY)
    if row is None:
        return None
    value = row.value
    key_id = ""
    if isinstance(value, dict):
        key_id = str(value.get("key_id") or value.get("id") or "")
    elif isinstance(value, str):
        key_id = value
    if not key_id:
        return None
    key = await session.get(ApiKey, key_id)
    if key is None or not key.is_active or key.revoked_at is not None:
        return None
    return key


async def find_default_key(
    session: AsyncSession,
) -> tuple[ApiKey | None, Literal["db", "env", "none"]]:
    """Read current grants in the request session, including across workers."""
    key = await db_default_key(session)
    if key is not None:
        return key, "db"
    plain = (settings.account_default_api_key or "").strip()
    if plain:
        from app.services.api_keys import ApiKeyService

        try:
            return await ApiKeyService(session).authenticate(plain), "env"
        except ServiceError:
            pass
    return None, "none"


async def get_default_key(session: AsyncSession) -> tuple[ApiKey, str]:
    key, source = await find_default_key(session)
    if key is None:
        raise ServiceError("服务端未配置默认 API Key", 503)
    return key, source


async def ensure_default_key(
    session: AsyncSession, *, created_by: int | None = None
) -> tuple[ApiKey, str | None, bool]:
    """Create the dedicated system default key when none is stored yet."""
    from app.services.api_keys import ApiKeyService

    existing, source = await find_default_key(session)
    if existing is not None and source == "db":
        return existing, None, False
    env_key = existing
    key, plaintext = await ApiKeyService(session).create(
        name="海驭默认",
        allowed_operations=env_key.allowed_operations if env_key else [],
        allowed_agent_ids=env_key.allowed_agent_ids if env_key else [],
        allowed_scenario_ids=env_key.allowed_scenario_ids if env_key else [],
        allowed_mcp_tool_ids=env_key.allowed_mcp_tool_ids if env_key else [],
        allowed_skill_ids=env_key.allowed_skill_ids if env_key else [],
        allowed_knowledge_base_ids=env_key.allowed_knowledge_base_ids if env_key else [],
        allowed_a2a_scenario_ids=env_key.allowed_a2a_scenario_ids if env_key else [],
        allowed_provider_keys=env_key.allowed_provider_keys if env_key else [],
        created_by=created_by,
        agent_daily_token_limit=env_key.agent_daily_token_limit if env_key else 0,
        relay_daily_token_limit=env_key.relay_daily_token_limit if env_key else 0,
        can_control_reasoning=env_key.can_control_reasoning if env_key else False,
        workstation_enabled=env_key.workstation_enabled if env_key else True,
        is_system_default=True,
    )
    row = await session.get(SystemSetting, SETTING_KEY)
    if row is None:
        row = SystemSetting(key=SETTING_KEY)
        session.add(row)
    row.value = {"key_id": key.id}
    row.updated_by = created_by
    row.updated_at = utcnow()
    await session.flush()
    return key, plaintext, True


async def record_default_key_update(session: AsyncSession, updated_by: int | None) -> None:
    row = await session.get(SystemSetting, SETTING_KEY)
    if row is not None:
        row.updated_by = updated_by
        row.updated_at = utcnow()
    await session.flush()


async def update_default_key(
    session: AsyncSession,
    *,
    allowed_provider_keys: list[str] | None = None,
    agent_daily_token_limit: int | None = None,
    relay_daily_token_limit: int | None = None,
    workstation_enabled: bool | None = None,
    updated_by: int | None = None,
) -> ApiKey:
    from app.services.api_keys import (
        ApiKeyService,
        validate_relay_provider_keys,
    )

    key = await db_default_key(session)
    if key is None:
        raise ServiceError("尚未启用系统默认 Key，请先落库启用", 400)
    if allowed_provider_keys is not None:
        await validate_relay_provider_keys(session, allowed_provider_keys)
    data: dict = {}
    if allowed_provider_keys is not None:
        data["allowed_provider_keys"] = allowed_provider_keys
    if agent_daily_token_limit is not None:
        data["agent_daily_token_limit"] = agent_daily_token_limit
    if relay_daily_token_limit is not None:
        data["relay_daily_token_limit"] = relay_daily_token_limit
    if workstation_enabled is not None:
        data["workstation_enabled"] = workstation_enabled
    if data:
        key = await ApiKeyService(session).update(key.id, data)
    await record_default_key_update(session, updated_by)
    return key


async def rotate_default_key(
    session: AsyncSession, *, updated_by: int | None = None
) -> tuple[ApiKey, str]:
    from app.services.api_keys import ApiKeyService

    key = await db_default_key(session)
    if key is None:
        raise ServiceError("尚未启用系统默认 Key，请先落库启用", 400)
    rotated, plaintext = await ApiKeyService(session).rotate(key.id, allow_system_default=True)
    await record_default_key_update(session, updated_by)
    return rotated, plaintext
