from __future__ import annotations

import hashlib
import re
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import llm_registry
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.models.agent import Agent, AgentScenario
from app.models.api_key import ApiKey
from app.models.base import utcnow
from app.models.end_user import EndUser
from app.models.llm import LlmProvider
from app.models.session import ChatSession
from app.services.end_user_ids import WORKSTATION_REF_PREFIX
from app.services.usage_stats import RELAY_CALL_POINT_PREFIX, daily_tokens_for_key

KEY_PREFIX = "oh_"
ACCOUNT_DEFAULT_KEY_ENV = "OH_ACCOUNT_DEFAULT_API_KEY"
KEY_PREFIX_DISPLAY_LEN = 12


def generate_plaintext() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def key_prefix(plain: str) -> str:
    return plain[:KEY_PREFIX_DISPLAY_LEN]


def _env_file_path() -> Path:
    env_file = settings.model_config.get("env_file") or ".env"
    path = Path(str(env_file))
    return path if path.is_absolute() else Path.cwd() / path


def _persist_default_account_key(plaintext: str) -> None:
    """Keep the env-configured default key in sync after a rotation.

    The running process reads the default key from ``OH_ACCOUNT_DEFAULT_API_KEY``;
    rotating the key without rewriting it would break every account login on the
    next request/restart. Write the env file atomically, then swap the in-memory
    settings value so the change applies without a restart.
    """
    path = _env_file_path()
    pattern = re.compile(rf"^{ACCOUNT_DEFAULT_KEY_ENV}=.*$", re.M)
    try:
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if pattern.search(text):
            text = pattern.sub(f"{ACCOUNT_DEFAULT_KEY_ENV}={plaintext}", text)
        else:
            if text and not text.endswith("\n"):
                text += "\n"
            text += f"{ACCOUNT_DEFAULT_KEY_ENV}={plaintext}\n"
        tmp = path.with_name(f"{path.name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        raise ServiceError(
            "重置成功但无法写入 .env，请手动更新 OH_ACCOUNT_DEFAULT_API_KEY",
            500,
        ) from exc
    settings.account_default_api_key = plaintext


def _is_account_default_key(key_hash: str) -> bool:
    plain = (settings.account_default_api_key or "").strip()
    return bool(plain) and hash_key(plain) == key_hash


def _clean_ids(values: list[str] | None) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values or []:
        cleaned = str(value).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


async def validate_agent_ids(
    session: AsyncSession, agent_ids: list[str] | None
) -> None:
    cleaned = _clean_ids(agent_ids)
    if not cleaned:
        return
    rows = (
        await session.execute(select(Agent.id).where(Agent.id.in_(cleaned)))
    ).scalars().all()
    found = set(rows)
    missing = [item for item in cleaned if item not in found]
    if missing:
        raise ServiceError(f"unknown agent: {missing[0]}", 400)


async def validate_scenario_ids(
    session: AsyncSession, scenario_ids: list[str] | None
) -> dict[str, str]:
    """Validate scenario ids exist; returns {scenario_id: agent_id}."""
    cleaned = _clean_ids(scenario_ids)
    if not cleaned:
        return {}
    rows = (
        await session.execute(
            select(AgentScenario.id, AgentScenario.agent_id).where(
                AgentScenario.id.in_(cleaned)
            )
        )
    ).all()
    found = {str(row[0]): str(row[1]) for row in rows}
    missing = [item for item in cleaned if item not in found]
    if missing:
        raise ServiceError(f"unknown role: {missing[0]}", 400)
    return found


async def validate_permissions(
    session: AsyncSession,
    *,
    allowed_operations: list[str],
    allowed_agent_ids: list[str],
    allowed_scenario_ids: list[str],
    operations: list[dict[str, Any]],
) -> None:
    known = {item["operationId"]: item for item in operations}
    unknown = [item for item in allowed_operations if item not in known]
    if unknown:
        raise ServiceError(f"unknown operation: {unknown[0]}", 400)

    selected = [known[item] for item in allowed_operations]
    if any(item.get("requiresAgent") for item in selected) and not allowed_agent_ids:
        raise ServiceError("chat operations require at least one agent", 400)
    if any(item.get("requiresRole") for item in selected) and not allowed_scenario_ids:
        raise ServiceError("chat operations require at least one role", 400)
    if allowed_scenario_ids and not allowed_agent_ids:
        raise ServiceError("roles require at least one agent", 400)

    await validate_agent_ids(session, allowed_agent_ids)
    found = await validate_scenario_ids(session, allowed_scenario_ids)
    if allowed_agent_ids and allowed_scenario_ids:
        foreign = [
            scenario_id
            for scenario_id, agent_id in found.items()
            if agent_id not in allowed_agent_ids
        ]
        if foreign:
            raise ServiceError(
                f"role does not belong to allowed agents: {foreign[0]}", 400
            )


async def validate_a2a_scenario_grants(
    session: AsyncSession, ids: list[str] | None
) -> None:
    """Every granted scenario id must exist (pre-authorization allowed)."""
    wanted = _clean_ids(ids)
    if not wanted:
        return
    rows = set(
        (
            await session.execute(
                select(AgentScenario.id).where(AgentScenario.id.in_(wanted))
            )
        ).scalars().all()
    )
    missing = [item for item in wanted if item not in rows]
    if missing:
        raise ServiceError("只能授权存在的场景", 400)


async def validate_relay_provider_keys(
    session: AsyncSession, provider_keys: list[str] | None
) -> None:
    """Only relay-enabled chat and embedding models may be attached to a key's relay whitelist."""
    cleaned = _clean_ids(provider_keys)
    if not cleaned:
        return
    rows = (
        await session.execute(
            select(
                LlmProvider.provider_key,
                LlmProvider.model_type,
                LlmProvider.relay_enabled,
            ).where(LlmProvider.provider_key.in_(cleaned))
        )
    ).all()
    found = {str(row[0]): row for row in rows}
    for key in cleaned:
        row = found.get(key)
        if row is None:
            raise ServiceError(f"unknown model: {key}", 400)
        if row[1] not in llm_registry.RELAY_MODEL_TYPES or not bool(row[2]):
            raise ServiceError(f"model is not enabled for relay: {key}", 400)


class ApiKeyService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list(
        self,
        *,
        keyword: str = "",
        offset: int = 0,
        limit: int = 20,
        default_key_id: str | None = None,
    ) -> tuple[list[ApiKey], int]:
        stmt = select(ApiKey)
        count_stmt = select(func.count(ApiKey.id))
        # Only the superuser management list includes the current system key.
        visible = ApiKey.is_system_default.is_(False)
        if default_key_id:
            visible = or_(visible, ApiKey.id == default_key_id)
            stmt = stmt.order_by((ApiKey.id == default_key_id).desc())
        stmt = stmt.where(visible)
        count_stmt = count_stmt.where(visible)
        if keyword.strip():
            pattern = f"%{keyword.strip()}%"
            condition = or_(ApiKey.name.like(pattern), ApiKey.key_prefix.like(pattern))
            stmt = stmt.where(condition)
            count_stmt = count_stmt.where(condition)
        stmt = stmt.order_by(ApiKey.created_at.desc())
        stmt = stmt.offset(max(0, offset)).limit(max(1, min(limit, 100)))
        rows = list((await self.session.execute(stmt)).scalars().all())
        total = int((await self.session.execute(count_stmt)).scalar_one())
        return rows, total

    async def get(self, key_id: str) -> ApiKey:
        key = await self.session.get(ApiKey, key_id)
        if key is None:
            raise ServiceError("API Key 不存在", 404)
        return key

    async def create(
        self,
        *,
        name: str,
        allowed_operations: list[str] | None,
        allowed_agent_ids: list[str] | None,
        allowed_scenario_ids: list[str] | None,
        allowed_provider_keys: list[str] | None = None,
        allowed_mcp_tool_ids: list[str] | None = None,
        allowed_skill_ids: list[str] | None = None,
        allowed_knowledge_base_ids: list[str] | None = None,
        allowed_a2a_scenario_ids: list[str] | None = None,
        created_by: int | None,
        agent_daily_token_limit: int = 0,
        relay_daily_token_limit: int = 0,
        can_control_reasoning: bool = False,
        workstation_enabled: bool = False,
        is_system_default: bool = False,
    ) -> tuple[ApiKey, str]:
        plaintext = generate_plaintext()
        key = ApiKey(
            name=name.strip()[:80],
            key_prefix=key_prefix(plaintext),
            key_hash=hash_key(plaintext),
            is_active=True,
            allowed_operations=_clean_ids(allowed_operations),
            allowed_agent_ids=_clean_ids(allowed_agent_ids),
            allowed_scenario_ids=_clean_ids(allowed_scenario_ids),
            allowed_mcp_tool_ids=_clean_ids(allowed_mcp_tool_ids),
            allowed_skill_ids=_clean_ids(allowed_skill_ids),
            allowed_knowledge_base_ids=_clean_ids(allowed_knowledge_base_ids),
            allowed_a2a_scenario_ids=_clean_ids(allowed_a2a_scenario_ids),
            allowed_provider_keys=_clean_ids(allowed_provider_keys) or None,
            agent_daily_token_limit=max(0, int(agent_daily_token_limit)),
            relay_daily_token_limit=max(0, int(relay_daily_token_limit)),
            can_control_reasoning=bool(can_control_reasoning),
            workstation_enabled=bool(workstation_enabled),
            is_system_default=bool(is_system_default),
            created_by=created_by,
        )
        self.session.add(key)
        await self.session.flush()
        await self.session.refresh(key)
        return key, plaintext

    async def update(self, key_id: str, data: dict[str, Any]) -> ApiKey:
        key = await self.get(key_id)
        if "name" in data and data["name"] is not None:
            name = str(data["name"]).strip()
            if not name:
                raise ServiceError("name is required", 400)
            key.name = name[:80]
        if "allowed_mcp_tool_ids" in data:
            key.allowed_mcp_tool_ids = _clean_ids(data["allowed_mcp_tool_ids"])
        if "allowed_skill_ids" in data:
            key.allowed_skill_ids = _clean_ids(data["allowed_skill_ids"])
        if "allowed_knowledge_base_ids" in data:
            key.allowed_knowledge_base_ids = _clean_ids(data["allowed_knowledge_base_ids"])
        if "allowed_a2a_scenario_ids" in data:
            key.allowed_a2a_scenario_ids = _clean_ids(data["allowed_a2a_scenario_ids"])
        if "allowed_operations" in data and data["allowed_operations"] is not None:
            key.allowed_operations = _clean_ids(data["allowed_operations"])
        if "allowed_agent_ids" in data and data["allowed_agent_ids"] is not None:
            key.allowed_agent_ids = _clean_ids(data["allowed_agent_ids"])
        if "allowed_scenario_ids" in data and data["allowed_scenario_ids"] is not None:
            key.allowed_scenario_ids = _clean_ids(data["allowed_scenario_ids"])
        if (
            "allowed_provider_keys" in data
            and data["allowed_provider_keys"] is not None
        ):
            key.allowed_provider_keys = _clean_ids(data["allowed_provider_keys"]) or None
        if (
            "agent_daily_token_limit" in data
            and data["agent_daily_token_limit"] is not None
        ):
            agent_limit = int(data["agent_daily_token_limit"])
            if agent_limit < 0:
                raise ServiceError("agent_daily_token_limit must be >= 0", 400)
            key.agent_daily_token_limit = agent_limit
        if (
            "relay_daily_token_limit" in data
            and data["relay_daily_token_limit"] is not None
        ):
            relay_limit = int(data["relay_daily_token_limit"])
            if relay_limit < 0:
                raise ServiceError("relay_daily_token_limit must be >= 0", 400)
            key.relay_daily_token_limit = relay_limit
        if (
            "can_control_reasoning" in data
            and data["can_control_reasoning"] is not None
        ):
            key.can_control_reasoning = bool(data["can_control_reasoning"])
        if (
            "workstation_enabled" in data
            and data["workstation_enabled"] is not None
        ):
            key.workstation_enabled = bool(data["workstation_enabled"])
        await self.session.flush()
        await self.session.refresh(key)
        return key

    async def rotate(
        self, key_id: str, *, allow_system_default: bool = False
    ) -> tuple[ApiKey, str]:
        """Reissue the plaintext secret while keeping every end-user row intact.

        App and workstation derive their identity as ``ohapp_`` + key_hash[:40],
        so a new secret yields a new ref. Re-pointing the existing end-user row
        to the new ref (its ``x_`` id never changes) preserves sessions, memory
        and scheduled tasks across a rotation.
        """
        key = await self.get(key_id)
        if key.is_system_default and not allow_system_default:
            raise ServiceError("请使用系统默认 Key 专用的轮换接口", 400)
        if not key.is_active or key.revoked_at is not None:
            raise ServiceError("请先启用该 Key 再重置密钥", 400)
        old_hash = key.key_hash
        is_default = (not key.is_system_default) and _is_account_default_key(old_hash)
        plaintext = generate_plaintext()
        key.key_prefix = key_prefix(plaintext)
        key.key_hash = hash_key(plaintext)
        await self.session.flush()
        await self.session.refresh(key)
        await self._repoint_derived_identity(key.id, old_hash, key.key_hash)
        await self.session.flush()
        if is_default:
            _persist_default_account_key(plaintext)
        return key, plaintext

    async def _repoint_derived_identity(
        self, api_key_id: str, old_hash: str, new_hash: str
    ) -> None:
        old_ref = WORKSTATION_REF_PREFIX + old_hash[:40]
        new_ref = WORKSTATION_REF_PREFIX + new_hash[:40]
        users = (
            await self.session.execute(
                select(EndUser).where(
                    EndUser.api_key_id == api_key_id,
                    EndUser.external_ref == old_ref,
                )
            )
        ).scalars().all()
        for user in users:
            user.external_ref = new_ref
            info = dict(user.basic_info or {})
            meta = info.get("_meta")
            if isinstance(meta, dict) and "external_user_id" in meta:
                info["_meta"] = {**meta, "external_user_id": new_ref}
                user.basic_info = info
        await self.session.execute(
            update(ChatSession)
            .where(
                ChatSession.api_key_id == api_key_id,
                ChatSession.external_user_id == old_ref,
            )
            .values(external_user_id=new_ref)
        )

    async def _protect_default_key(self, key: ApiKey) -> None:
        from app.services.account_default_key import db_default_key

        # A legacy env key stops being the fallback to protect once a dedicated
        # database key is active. Keep the same rule for revoke and delete.
        if key.is_system_default or (
            _is_account_default_key(key.key_hash) and await db_default_key(self.session) is None
        ):
            raise ServiceError("不能吊销或删除当前系统默认 Key", 400)

    async def delete(self, key_id: str) -> None:
        """Hard-delete a revoked key after checking the active default."""
        key = await self.get(key_id)
        if key.revoked_at is None:
            raise ServiceError("仅可删除已吊销的 API Key，请先吊销", 400)
        await self._protect_default_key(key)
        await self.session.delete(key)
        await self.session.flush()

    async def revoke(self, key_id: str) -> ApiKey:
        key = await self.get(key_id)
        await self._protect_default_key(key)
        key.is_active = False
        key.revoked_at = utcnow()
        await self.session.flush()
        await self.session.refresh(key)
        return key

    async def activate(self, key_id: str) -> ApiKey:
        key = await self.get(key_id)
        key.is_active = True
        key.revoked_at = None
        await self.session.flush()
        await self.session.refresh(key)
        return key

    async def authenticate(self, plaintext: str | None) -> ApiKey:
        raw = (plaintext or "").strip()
        if not raw:
            raise ServiceError("missing api key", 401)
        key = (
            await self.session.execute(
                select(ApiKey).where(ApiKey.key_hash == hash_key(raw))
            )
        ).scalar_one_or_none()
        if key is None:
            raise ServiceError("invalid api key", 401)
        if not key.is_active or key.revoked_at is not None:
            raise ServiceError("api key revoked", 401)
        return key


async def enforce_daily_token_limit(
    session: AsyncSession, api_key_id: str, *, scope: str = "agent"
) -> int | None:
    """Check the daily cap and return remaining tokens for multi-call requests."""
    if not settings.usage_stats_enabled or not api_key_id:
        return
    key = await session.get(ApiKey, api_key_id)
    if key is None:
        return
    if scope == "relay":
        limit = key.relay_daily_token_limit
        call_point_prefix = RELAY_CALL_POINT_PREFIX
        exclude_call_point_prefix = ""
    else:
        limit = key.agent_daily_token_limit
        call_point_prefix = ""
        exclude_call_point_prefix = RELAY_CALL_POINT_PREFIX
    if limit <= 0:
        return
    used = await daily_tokens_for_key(
        session,
        key.id,
        call_point_prefix=call_point_prefix,
        exclude_call_point_prefix=exclude_call_point_prefix,
    )
    if used >= limit:
        label = "relay " if scope == "relay" else ""
        raise ServiceError(
            f"api key {label}daily token limit exceeded ({used}/{limit})",
            429,
        )
    return limit - used


async def touch_last_used(key_id: str) -> None:
    threshold = utcnow() - timedelta(seconds=max(0, settings.api_key_touch_seconds))
    try:
        async with SessionLocal() as session:
            await session.execute(
                update(ApiKey)
                .where(
                    ApiKey.id == key_id,
                    or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at < threshold),
                )
                .values(last_used_at=utcnow())
            )
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - usage tracking must never break auth
        logger.warning("[api-key] touch last_used failed key={} err={}", key_id, str(exc)[:200])