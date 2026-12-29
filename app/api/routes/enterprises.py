from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from app.api.deps import SessionDep, require_permission
from app.core.errors import ServiceError
from app.models.api_key import ApiKey
from app.models.end_user import EndUser, EndUserEnterprise, Enterprise
from app.schemas import (
    EnterpriseBindingCreate,
    EnterpriseBindingList,
    EnterpriseBindingOut,
    EnterpriseBindingUpdate,
    EnterpriseCreate,
    EnterpriseList,
    EnterpriseOut,
    EnterpriseUpdate,
)
from app.services.end_user_ids import normalize_external_ref
from app.services.enterprises import (
    count_enterprise_bindings,
    create_enterprise,
    delete_binding,
    delete_enterprise,
    ensure_binding,
    enterprise_public,
    list_enterprise_bindings,
    list_enterprises,
    update_enterprise,
    verify_enterprise_access,
)

router = APIRouter(prefix="/enterprises", tags=["enterprises"])


async def _api_key_names(session, enterprises: list[Enterprise]) -> dict[str, str]:
    ids = {item.api_key_id for item in enterprises if item and item.api_key_id}
    if not ids:
        return {}
    rows = (
        await session.execute(select(ApiKey.id, ApiKey.name).where(ApiKey.id.in_(ids)))
    ).all()
    return {str(key_id): str(name) for key_id, name in rows}


def _enterprise_out(
    enterprise: Enterprise,
    *,
    api_key_name: str = "",
    binding_count: int = 0,
) -> EnterpriseOut:
    data = enterprise_public(enterprise)
    return EnterpriseOut(
        id=enterprise.id,
        api_key_id=enterprise.api_key_id or "",
        api_key_name=api_key_name,
        external_ref=data["external_ref"],
        name=enterprise.name,
        industry=enterprise.industry or "",
        scale=enterprise.scale or "",
        location=enterprise.location or "",
        website=enterprise.website or "",
        description=enterprise.description or "",
        binding_count=binding_count,
        created_at=enterprise.created_at,
        updated_at=enterprise.updated_at,
    )


def _binding_out(
    binding: EndUserEnterprise,
    *,
    user: EndUser | None = None,
    enterprise: Enterprise | None = None,
) -> EnterpriseBindingOut:
    user_name = ""
    if user is not None and isinstance(user.basic_info, dict):
        user_name = str(user.basic_info.get("name") or "")
    return EnterpriseBindingOut(
        id=binding.id,
        user_id=binding.user_id,
        user_ref=(user.external_ref or "") if user is not None else "",
        user_name=user_name,
        enterprise_id=binding.enterprise_id,
        enterprise_name=enterprise.name if enterprise is not None else "",
        role=binding.role or "",
        department=binding.department or "",
        contact_info=dict(binding.contact_info or {}),
        is_primary=bool(binding.is_primary),
        source=binding.source or "",
        created_at=binding.created_at,
        updated_at=binding.updated_at,
    )


@router.get(
    "",
    response_model=EnterpriseList,
    dependencies=[Depends(require_permission("enduser:view"))],
)
async def list_enterprise_rows(
    session: SessionDep,
    keyword: str = "",
    api_key_id: str = "",
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
) -> EnterpriseList:
    rows, total = await list_enterprises(
        session,
        keyword=keyword,
        api_key_id=api_key_id,
        offset=offset,
        limit=limit,
    )
    names = await _api_key_names(session, rows)
    counts = await count_enterprise_bindings(session, [row.id for row in rows])
    return EnterpriseList(
        items=[
            _enterprise_out(
                row,
                api_key_name=names.get(row.api_key_id or "", ""),
                binding_count=counts.get(row.id, 0),
            )
            for row in rows
        ],
        total=total,
    )


@router.post(
    "",
    response_model=EnterpriseOut,
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def create_enterprise_row(
    payload: EnterpriseCreate, session: SessionDep
) -> EnterpriseOut:
    data = payload.model_dump()
    api_key_id = str(data.pop("api_key_id", "") or "")
    if data.get("external_ref"):
        data["external_ref"] = normalize_external_ref(str(data["external_ref"]))
    enterprise, _created = await create_enterprise(
        session, data, api_key_id=api_key_id
    )
    await session.commit()
    names = await _api_key_names(session, [enterprise])
    return _enterprise_out(
        enterprise, api_key_name=names.get(enterprise.api_key_id or "", "")
    )


@router.get(
    "/{enterprise_id}",
    response_model=EnterpriseOut,
    dependencies=[Depends(require_permission("enduser:view"))],
)
async def get_enterprise_row(enterprise_id: str, session: SessionDep) -> EnterpriseOut:
    enterprise = await verify_enterprise_access(session, enterprise_id)
    names = await _api_key_names(session, [enterprise])
    counts = await count_enterprise_bindings(session, [enterprise.id])
    return _enterprise_out(
        enterprise,
        api_key_name=names.get(enterprise.api_key_id or "", ""),
        binding_count=counts.get(enterprise.id, 0),
    )


@router.put(
    "/{enterprise_id}",
    response_model=EnterpriseOut,
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def update_enterprise_row(
    enterprise_id: str, payload: EnterpriseUpdate, session: SessionDep
) -> EnterpriseOut:
    enterprise = await verify_enterprise_access(session, enterprise_id)
    data = payload.model_dump(exclude_unset=True)
    if data.get("external_ref"):
        data["external_ref"] = normalize_external_ref(str(data["external_ref"]))
    await update_enterprise(session, enterprise, data)
    await session.commit()
    names = await _api_key_names(session, [enterprise])
    counts = await count_enterprise_bindings(session, [enterprise.id])
    return _enterprise_out(
        enterprise,
        api_key_name=names.get(enterprise.api_key_id or "", ""),
        binding_count=counts.get(enterprise.id, 0),
    )


@router.delete(
    "/{enterprise_id}",
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def delete_enterprise_row(enterprise_id: str, session: SessionDep) -> dict[str, bool]:
    enterprise = await verify_enterprise_access(session, enterprise_id)
    await delete_enterprise(session, enterprise)
    await session.commit()
    return {"ok": True}


@router.get(
    "/{enterprise_id}/users",
    response_model=EnterpriseBindingList,
    dependencies=[Depends(require_permission("enduser:view"))],
)
async def list_enterprise_users(
    enterprise_id: str, session: SessionDep
) -> EnterpriseBindingList:
    enterprise = await verify_enterprise_access(session, enterprise_id)
    rows = await list_enterprise_bindings(session, enterprise.id)
    return EnterpriseBindingList(
        items=[
            _binding_out(binding, user=user, enterprise=enterprise)
            for binding, user in rows
        ],
        total=len(rows),
    )


@router.post(
    "/{enterprise_id}/bindings",
    response_model=EnterpriseBindingOut,
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def add_enterprise_binding(
    enterprise_id: str,
    payload: EnterpriseBindingCreate,
    session: SessionDep,
) -> EnterpriseBindingOut:
    enterprise = await verify_enterprise_access(session, enterprise_id)
    user = await session.get(EndUser, payload.user_id)
    if user is None:
        raise ServiceError("user not found", 404)
    binding = await ensure_binding(
        session,
        user,
        enterprise,
        role=payload.role,
        department=payload.department,
        contact_info=payload.contact_info,
        is_primary=payload.is_primary,
        source=payload.source,
    )
    await session.commit()
    return _binding_out(binding, user=user, enterprise=enterprise)


@router.put(
    "/{enterprise_id}/bindings/{binding_id}",
    response_model=EnterpriseBindingOut,
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def update_enterprise_binding(
    enterprise_id: str,
    binding_id: str,
    payload: EnterpriseBindingUpdate,
    session: SessionDep,
) -> EnterpriseBindingOut:
    enterprise = await verify_enterprise_access(session, enterprise_id)
    binding = await session.get(EndUserEnterprise, binding_id)
    if binding is None or binding.enterprise_id != enterprise.id:
        raise ServiceError("binding not found", 404)
    user = await session.get(EndUser, binding.user_id)
    data = payload.model_dump(exclude_unset=True)
    if user is not None:
        binding = await ensure_binding(
            session,
            user,
            enterprise,
            role=data.get("role"),
            department=data.get("department"),
            contact_info=data.get("contact_info"),
            is_primary=data.get("is_primary"),
        )
    await session.commit()
    return _binding_out(binding, user=user, enterprise=enterprise)


@router.delete(
    "/{enterprise_id}/bindings/{binding_id}",
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def remove_enterprise_binding(
    enterprise_id: str, binding_id: str, session: SessionDep
) -> dict[str, bool]:
    enterprise = await verify_enterprise_access(session, enterprise_id)
    binding = await session.get(EndUserEnterprise, binding_id)
    if binding is None or binding.enterprise_id != enterprise.id:
        raise ServiceError("binding not found", 404)
    await delete_binding(session, binding)
    await session.commit()
    return {"ok": True}
