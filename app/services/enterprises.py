"""Enterprise (organization) customers and contact-enterprise bindings.

An ``Enterprise`` is an organization facing the agent; ``EndUserEnterprise``
binds a contact (``EndUser``) to an enterprise with the role, department and
work contact info they hold *in that enterprise*. The current counterpart of a
conversation is resolved from, in priority order: request id, session id,
scenario default enterprise, then the contact's primary/unique binding.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.models.agent import AgentScenario
from app.models.base import utcnow
from app.models.end_user import EndUser, EndUserEnterprise, Enterprise
from app.services.counterpart_config import counterpart_config

ENTERPRISE_NAME_MAX = 120
# Superuser admin-debug fallback enterprise: auto-created and bound when a
# superuser debugs a scenario whose counterpart needs an enterprise.
SUPERUSER_DEBUG_ENTERPRISE_NAME = "薄荷健康"
ENTERPRISE_FIELD_MAX = {
    "industry": 120,
    "scale": 64,
    "location": 200,
    "website": 300,
    "description": 2000,
    "external_ref": 64,
}


def _text_field(data: dict[str, Any], key: str, limit: int = ENTERPRISE_NAME_MAX) -> str:
    value = str(data.get(key) or "").strip()
    if len(value) > limit:
        raise ServiceError(f"{key} must be at most {limit} characters", 400)
    return value


def _validate_contact_info(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ServiceError("contact_info must be a JSON object", 400)
    return dict(value)


def enterprise_public(enterprise: Enterprise) -> dict[str, Any]:
    return {
        "id": enterprise.id,
        "name": enterprise.name,
        "industry": enterprise.industry or "",
        "scale": enterprise.scale or "",
        "location": enterprise.location or "",
        "website": enterprise.website or "",
        "description": enterprise.description or "",
        "external_ref": enterprise.external_ref or "",
    }


def binding_public(binding: EndUserEnterprise) -> dict[str, Any]:
    return {
        "id": binding.id,
        "user_id": binding.user_id,
        "enterprise_id": binding.enterprise_id,
        "role": binding.role or "",
        "department": binding.department or "",
        "contact_info": dict(binding.contact_info or {}),
        "is_primary": bool(binding.is_primary),
        "source": binding.source or "",
    }


def _scoped_enterprise_filter(end_user: EndUser | None, api_key_id: str = ""):
    """Enterprises visible to a caller: same API key scope (internal sees all)."""
    scope = (api_key_id or (end_user.api_key_id if end_user else "") or "").strip()
    if not scope:
        return None
    return Enterprise.api_key_id == scope


async def verify_enterprise_access(
    db: AsyncSession, enterprise_id: str, *, end_user: EndUser | None = None
) -> Enterprise:
    enterprise = await db.get(Enterprise, enterprise_id)
    if enterprise is None:
        raise ServiceError("enterprise not found", 404)
    scoped = _scoped_enterprise_filter(end_user)
    if scoped is not None and enterprise.api_key_id and enterprise.api_key_id != (
        end_user.api_key_id if end_user else ""
    ):
        raise ServiceError("enterprise not found", 404)
    return enterprise


async def get_binding(
    db: AsyncSession, user_id: str, enterprise_id: str
) -> EndUserEnterprise | None:
    return (
        await db.execute(
            select(EndUserEnterprise).where(
                EndUserEnterprise.user_id == user_id,
                EndUserEnterprise.enterprise_id == enterprise_id,
                EndUserEnterprise.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def ensure_binding(
    db: AsyncSession,
    user: EndUser,
    enterprise: Enterprise,
    *,
    role: str | None = None,
    department: str | None = None,
    contact_info: dict[str, Any] | None = None,
    is_primary: bool | None = None,
    source: str = "",
) -> EndUserEnterprise:
    binding = await get_binding(db, user.id, enterprise.id)
    if binding is None:
        binding = EndUserEnterprise(
            user_id=user.id,
            enterprise_id=enterprise.id,
            role=(role or "").strip()[:64],
            department=(department or "").strip()[:64],
            contact_info=_validate_contact_info(contact_info),
            is_primary=bool(is_primary),
            source=(source or "")[:32],
        )
        db.add(binding)
    else:
        if role is not None:
            binding.role = role.strip()[:64]
        if department is not None:
            binding.department = department.strip()[:64]
        if contact_info is not None:
            binding.contact_info = _validate_contact_info(contact_info)
        if is_primary is not None:
            binding.is_primary = bool(is_primary)
        if source:
            binding.source = source[:32]
        binding.updated_at = utcnow()
    if is_primary:
        others = (
            await db.execute(
                select(EndUserEnterprise).where(
                    EndUserEnterprise.user_id == user.id,
                    EndUserEnterprise.enterprise_id != enterprise.id,
                    EndUserEnterprise.is_primary.is_(True),
                    EndUserEnterprise.deleted_at.is_(None),
                )
            )
        ).scalars().all()
        for other in others:
            other.is_primary = False
    await db.flush()
    return binding


async def create_enterprise(
    db: AsyncSession,
    data: dict[str, Any],
    *,
    api_key_id: str = "",
) -> tuple[Enterprise, bool]:
    """Idempotent create: reuse by external_ref, then by (scope, name)."""
    name = _text_field(data, "name", ENTERPRISE_NAME_MAX)
    if not name:
        raise ServiceError("name is required", 400)
    fields = {
        key: _text_field(data, key, limit)
        for key, limit in ENTERPRISE_FIELD_MAX.items()
        if data.get(key) is not None
    }
    external_ref = fields.get("external_ref") or None
    scope = (api_key_id or "").strip() or None
    existing: Enterprise | None = None
    if external_ref:
        existing = (
            await db.execute(
                select(Enterprise).where(
                    Enterprise.api_key_id == scope,
                    Enterprise.external_ref == external_ref,
                )
            )
        ).scalar_one_or_none()
    if existing is None:
        existing = (
            await db.execute(
                select(Enterprise).where(
                    Enterprise.api_key_id == scope,
                    Enterprise.name == name,
                )
            )
        ).scalar_one_or_none()
    if existing is not None:
        if name and existing.name != name:
            existing.name = name
        for key, value in fields.items():
            if value:
                setattr(existing, key, value)
        existing.updated_at = utcnow()
        await db.flush()
        return existing, False
    enterprise = Enterprise(
        api_key_id=scope,
        name=name,
        external_ref=external_ref,
        industry=fields.get("industry", ""),
        scale=fields.get("scale", ""),
        location=fields.get("location", ""),
        website=fields.get("website", ""),
        description=fields.get("description", ""),
    )
    db.add(enterprise)
    await db.flush()
    return enterprise, True


async def update_enterprise(
    db: AsyncSession, enterprise: Enterprise, data: dict[str, Any]
) -> Enterprise:
    if "name" in data and data.get("name") is not None:
        name = _text_field(data, "name", ENTERPRISE_NAME_MAX)
        if not name:
            raise ServiceError("name must not be empty", 400)
        enterprise.name = name
    for key, limit in ENTERPRISE_FIELD_MAX.items():
        if key in data and data.get(key) is not None:
            setattr(enterprise, key, _text_field(data, key, limit))
    if "extra" in data and data.get("extra") is not None:
        if not isinstance(data["extra"], dict):
            raise ServiceError("extra must be a JSON object", 400)
        enterprise.extra = dict(data["extra"])
    enterprise.updated_at = utcnow()
    await db.flush()
    return enterprise


async def list_enterprises(
    db: AsyncSession,
    *,
    keyword: str = "",
    api_key_id: str = "",
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[Enterprise], int]:
    stmt = select(Enterprise)
    count_stmt = select(func.count(Enterprise.id))
    if api_key_id.strip():
        stmt = stmt.where(Enterprise.api_key_id == api_key_id.strip())
        count_stmt = count_stmt.where(Enterprise.api_key_id == api_key_id.strip())
    if keyword.strip():
        pattern = f"%{keyword.strip()}%"
        stmt = stmt.where(Enterprise.name.like(pattern))
        count_stmt = count_stmt.where(Enterprise.name.like(pattern))
    stmt = stmt.order_by(Enterprise.created_at.desc())
    stmt = stmt.offset(max(0, offset)).limit(max(1, min(limit, 100)))
    rows = list((await db.execute(stmt)).scalars().all())
    total = int((await db.execute(count_stmt)).scalar_one())
    return rows, total


async def list_user_enterprises(
    db: AsyncSession, user_id: str
) -> list[tuple[EndUserEnterprise, Enterprise]]:
    rows = (
        await db.execute(
            select(EndUserEnterprise, Enterprise)
            .join(Enterprise, Enterprise.id == EndUserEnterprise.enterprise_id)
            .where(
                EndUserEnterprise.user_id == user_id,
                EndUserEnterprise.deleted_at.is_(None),
            )
            .order_by(EndUserEnterprise.is_primary.desc(), EndUserEnterprise.created_at.asc())
        )
    ).all()
    return [(binding, enterprise) for binding, enterprise in rows]


async def list_enterprise_bindings(
    db: AsyncSession, enterprise_id: str
) -> list[tuple[EndUserEnterprise, EndUser]]:
    rows = (
        await db.execute(
            select(EndUserEnterprise, EndUser)
            .join(EndUser, EndUser.id == EndUserEnterprise.user_id)
            .where(
                EndUserEnterprise.enterprise_id == enterprise_id,
                EndUserEnterprise.deleted_at.is_(None),
            )
            .order_by(EndUserEnterprise.is_primary.desc(), EndUserEnterprise.created_at.asc())
        )
    ).all()
    return [(binding, user) for binding, user in rows]


async def count_enterprise_bindings(
    db: AsyncSession, enterprise_ids: list[str]
) -> dict[str, int]:
    if not enterprise_ids:
        return {}
    rows = (
        await db.execute(
            select(EndUserEnterprise.enterprise_id, func.count(EndUserEnterprise.id))
            .where(
                EndUserEnterprise.enterprise_id.in_(enterprise_ids),
                EndUserEnterprise.deleted_at.is_(None),
            )
            .group_by(EndUserEnterprise.enterprise_id)
        )
    ).all()
    return {str(enterprise_id): int(count) for enterprise_id, count in rows}


async def delete_enterprise(db: AsyncSession, enterprise: Enterprise) -> None:
    rows = (
        await db.execute(select(AgentScenario.id, AgentScenario.extra))
    ).all()
    referencing = [
        scenario_id
        for scenario_id, extra in rows
        if counterpart_config(extra)["default_enterprise_id"] == enterprise.id
    ]
    if referencing:
        raise ServiceError(
            f"该企业被 {len(referencing)} 个场景设为默认企业，请先调整场景配置再删除",
            409,
        )
    await db.delete(enterprise)
    await db.flush()


async def delete_binding(db: AsyncSession, binding: EndUserEnterprise) -> None:
    await db.delete(binding)
    await db.flush()


async def resolve_current_enterprise(
    db: AsyncSession,
    *,
    scenario: AgentScenario | None,
    end_user: EndUser | None,
    request_enterprise_id: str = "",
    session_enterprise_id: str = "",
    auto_enterprise_name: str = "",
) -> tuple[Enterprise | None, EndUserEnterprise | None]:
    """Pick the counterpart enterprise for this turn.

    Priority: request id > session id > scenario default > superuser debug auto
    enterprise > primary/unique binding. A deleted session/default enterprise
    falls through to re-resolve. Unresolvable multi-bindings and uninitialized
    ``init_api`` scenarios raise 409.
    """
    config = counterpart_config(scenario.extra if scenario is not None else None)
    ctype = config["type"]
    if ctype == "person" or end_user is None:
        return None, None

    request_id = (request_enterprise_id or "").strip()
    if request_id:
        enterprise = await verify_enterprise_access(db, request_id, end_user=end_user)
        binding = await get_binding(db, end_user.id, enterprise.id)
        if binding is None:
            raise ServiceError("该用户尚未绑定该企业，请先初始化", 409)
        return enterprise, binding

    session_id = (session_enterprise_id or "").strip()
    if session_id:
        try:
            enterprise = await verify_enterprise_access(db, session_id, end_user=end_user)
        except ServiceError as exc:
            if exc.status_code != 404:
                raise
            enterprise = None
        if enterprise is not None:
            binding = await get_binding(db, end_user.id, enterprise.id)
            if binding is not None:
                return enterprise, binding
        # A session pinned to a deleted enterprise, or one the user is no longer
        # bound to, is stale; fall through to re-resolve rather than leaking the old org.

    default_id = config["default_enterprise_id"]
    if default_id:
        try:
            enterprise = await verify_enterprise_access(db, default_id, end_user=end_user)
        except ServiceError as exc:
            if exc.status_code != 404:
                raise
        else:
            binding = await ensure_binding(
                db, end_user, enterprise, source="scenario_default"
            )
            return enterprise, binding

    auto_name = (auto_enterprise_name or "").strip()
    if auto_name:
        enterprise, _created = await create_enterprise(db, {"name": auto_name})
        binding = await get_binding(db, end_user.id, enterprise.id)
        if binding is None:
            has_other = bool(await list_user_enterprises(db, end_user.id))
            binding = await ensure_binding(
                db,
                end_user,
                enterprise,
                is_primary=not has_other,
                source="admin_debug",
            )
        return enterprise, binding

    rows = await list_user_enterprises(db, end_user.id)
    if len(rows) == 1:
        binding, enterprise = rows[0]
        return enterprise, binding
    if len(rows) > 1:
        primaries = [item for item in rows if item[0].is_primary]
        if len(primaries) == 1:
            binding, enterprise = primaries[0]
            return enterprise, binding
        raise ServiceError("该用户绑定了多个企业，请指定本次对话所属企业", 409)

    if ctype == "organization":
        if config["organization_source"] == "init_api":
            raise ServiceError("当前场景启用企业客户，请先初始化联系人所属企业", 409)
        if config["organization_source"] == "scenario_default":
            raise ServiceError("当前场景未配置有效的默认企业，请联系管理员", 409)
    return None, None
