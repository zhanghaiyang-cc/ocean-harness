from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from app.api.deps import (
    CurrentPrincipal,
    SessionDep,
    require_any_permission,
    require_permission,
)
from app.api.routes.sessions import _session_out
from app.core.errors import ServiceError
from app.models.api_key import ApiKey
from app.models.end_user import Enterprise
from app.models.end_user_account import EndUserAccount
from app.models.end_user_cancellation import EndUserCancellation
from app.schemas import (
    EndUserAccountOut,
    EndUserCreate,
    EndUserEnterpriseCreate,
    EndUserList,
    EndUserMemoryClear,
    EndUserMemoryDelete,
    EndUserMemoryInfoDelete,
    EndUserMemoryInfoItem,
    EndUserMemoryItem,
    EndUserMemoryOut,
    EndUserOut,
    EndUserUpdate,
    EnterpriseBindingList,
    EnterpriseBindingOut,
    SessionList,
)
from app.services import account_default_key, end_user_accounts
from app.services.api_keys import (
    _clean_ids,
    validate_agent_ids,
    validate_relay_provider_keys,
    validate_scenario_ids,
)
from app.services.end_user_ids import ADMIN_DEBUG_SCOPE_ID, ADMIN_DEBUG_SCOPE_NAME
from app.services.end_users import EndUserService
from app.services.enterprises import (
    ensure_binding,
    list_user_enterprises,
    verify_enterprise_access,
)
from app.services.sessions import SessionRepository
from app.services.user_memory import (
    clear_memory,
    delete_info_field,
    delete_profile_item,
    load_active_items,
    memory_info_items,
    render_items_text,
)

router = APIRouter(prefix="/users", tags=["end-users"])


def _out(
    user,
    session_count: int = 0,
    agent_ids: list[str] | None = None,
    agent_names: list[str] | None = None,
    api_key_name: str = "",
    account: EndUserAccount | None = None,
    inherited_agent_ids: list[str] | None = None,
    cancellation: EndUserCancellation | None = None,
) -> EndUserOut:
    account_out = (
        EndUserAccountOut(
            nickname=account.nickname,
            email=account.email or "",
            phone=account.phone or "",
            status=account.status,
            last_login_at=account.last_login_at,
            allowed_agent_ids=account.allowed_agent_ids,
            allowed_scenario_ids=account.allowed_scenario_ids,
            allowed_provider_keys=account.allowed_provider_keys,
            inherited_agent_ids=inherited_agent_ids or [],
            cancelled_at=account.cancelled_at,
            original_email=cancellation.original_email if cancellation else "",
        )
        if account is not None
        else None
    )
    return EndUserOut.model_validate(user).model_copy(
        update={
            "session_count": session_count,
            "agent_ids": agent_ids or [],
            "agent_names": agent_names or [],
            "api_key_name": api_key_name,
            "account": account_out,
        }
    )


async def _inherited_agent_ids(session) -> list[str]:
    key, _source = await account_default_key.find_default_key(session)
    return list(key.allowed_agent_ids or []) if key is not None else []


async def _accounts_by_user(session, users) -> dict[str, EndUserAccount]:
    user_ids = [user.id for user in users if user]
    if not user_ids:
        return {}
    rows = (
        await session.execute(
            select(EndUserAccount).where(EndUserAccount.user_id.in_(user_ids))
        )
    ).scalars().all()
    return {row.user_id: row for row in rows}


async def _cancellations_by_user(session, users) -> dict[str, EndUserCancellation]:
    user_ids = [user.id for user in users if user]
    if not user_ids:
        return {}
    rows = (
        await session.execute(
            select(EndUserCancellation).where(
                EndUserCancellation.user_id.in_(user_ids)
            )
        )
    ).scalars().all()
    return {row.user_id: row for row in rows}


async def _api_key_names(session, users) -> dict[str, str]:
    key_ids = {user.api_key_id for user in users if user.api_key_id}
    if not key_ids:
        return {}
    names: dict[str, str] = {}
    if ADMIN_DEBUG_SCOPE_ID in key_ids:
        names[ADMIN_DEBUG_SCOPE_ID] = ADMIN_DEBUG_SCOPE_NAME
        key_ids.discard(ADMIN_DEBUG_SCOPE_ID)
    if not key_ids:
        return names
    rows = (
        await session.execute(
            select(ApiKey.id, ApiKey.name).where(ApiKey.id.in_(key_ids))
        )
    ).all()
    names.update({str(key_id): str(name) for key_id, name in rows})
    return names


@router.get(
    "",
    response_model=EndUserList,
    dependencies=[Depends(require_permission("enduser:view"))],
)
async def list_users(
    session: SessionDep,
    principal: CurrentPrincipal,
    keyword: str = "",
    user_ref: str = "",
    offset: int = 0,
    limit: int = 20,
) -> EndUserList:
    service = EndUserService(session)
    users, total = await service.list(
        keyword=keyword,
        user_ref=user_ref,
        offset=offset,
        limit=limit,
        agent_ids=principal.agent_scope,
    )
    user_ids = [user.id for user in users]
    counts = await service.session_counts(user_ids, agent_ids=principal.agent_scope)
    agents_map = await service.agents_for_users(
        user_ids, agent_ids=principal.agent_scope
    )
    key_names = await _api_key_names(session, users)
    accounts = await _accounts_by_user(session, users)
    cancellations = await _cancellations_by_user(session, users)
    inherited_agents = await _inherited_agent_ids(session) if accounts else []
    return EndUserList(
        items=[
            _out(
                user,
                counts.get(user.id, 0),
                agents_map.get(user.id, {}).get("agent_ids"),
                agents_map.get(user.id, {}).get("agent_names"),
                key_names.get(user.api_key_id or "", ""),
                accounts.get(user.id),
                inherited_agents,
                cancellations.get(user.id),
            )
            for user in users
        ],
        total=total,
    )


@router.post(
    "",
    response_model=EndUserOut,
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def create_user(
    payload: EndUserCreate, session: SessionDep, principal: CurrentPrincipal
) -> EndUserOut:
    end_user = await EndUserService(session).create(payload.model_dump())
    await session.commit()
    return _out(end_user)


@router.get(
    "/{user_id}/sessions",
    response_model=SessionList,
    dependencies=[
        Depends(
            require_any_permission("enduser:view", "session:view", "chat:debug")
        )
    ],
)
async def list_user_sessions(
    user_id: str,
    session: SessionDep,
    principal: CurrentPrincipal,
    offset: int = 0,
    limit: int = 20,
) -> SessionList:
    await EndUserService(session).ensure_visible(user_id, principal.agent_scope)
    repo = SessionRepository(session)
    rows, total = await repo.list(
        user_id=user_id,
        offset=offset,
        limit=limit,
        agent_ids=principal.agent_scope,
    )
    return SessionList(
        items=[await _session_out(session, row, repo) for row in rows],
        total=total,
    )


@router.get(
    "/{user_id}",
    response_model=EndUserOut,
    dependencies=[Depends(require_permission("enduser:view"))],
)
async def get_user(
    user_id: str, session: SessionDep, principal: CurrentPrincipal
) -> EndUserOut:
    service = EndUserService(session)
    end_user = await service.ensure_visible(user_id, principal.agent_scope)
    agents_map = await service.agents_for_users(
        [user_id], agent_ids=principal.agent_scope
    )
    item = agents_map.get(user_id, {})
    key_names = await _api_key_names(session, [end_user])
    accounts = await _accounts_by_user(session, [end_user])
    cancellations = await _cancellations_by_user(session, [end_user])
    inherited_agents = await _inherited_agent_ids(session) if accounts else []
    return _out(
        end_user,
        await service.session_count(user_id, agent_ids=principal.agent_scope),
        item.get("agent_ids"),
        item.get("agent_names"),
        key_names.get(end_user.api_key_id or "", ""),
        accounts.get(user_id),
        inherited_agents,
        cancellations.get(user_id),
    )


@router.put(
    "/{user_id}",
    response_model=EndUserOut,
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def update_user(
    user_id: str,
    payload: EndUserUpdate,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> EndUserOut:
    service = EndUserService(session)
    await service.ensure_visible(user_id, principal.agent_scope)
    data = payload.model_dump(exclude_unset=True)
    scope_fields = (
        "allowed_agent_ids",
        "allowed_scenario_ids",
        "allowed_provider_keys",
    )
    scope_patch = {
        name: data.pop(name) for name in scope_fields if name in data
    }
    end_user = await service.update(user_id, data)
    if scope_patch:
        account = await session.get(EndUserAccount, user_id)
        if account is None:
            raise ServiceError("该用户没有登录账号", 400)
        if account.status == end_user_accounts.ACCOUNT_CANCELLED:
            raise ServiceError("账号已注销，不可修改访问范围", 409)
        for name, value in scope_patch.items():
            if value is None:
                setattr(account, name, None)
                continue
            cleaned = _clean_ids(value)
            if name == "allowed_agent_ids":
                await validate_agent_ids(session, cleaned)
            elif name == "allowed_scenario_ids":
                await validate_scenario_ids(session, cleaned)
            else:
                await validate_relay_provider_keys(session, cleaned)
            setattr(account, name, cleaned)
    await session.commit()
    agents_map = await service.agents_for_users(
        [user_id], agent_ids=principal.agent_scope
    )
    item = agents_map.get(user_id, {})
    key_names = await _api_key_names(session, [end_user])
    accounts = await _accounts_by_user(session, [end_user])
    cancellations = await _cancellations_by_user(session, [end_user])
    inherited_agents = await _inherited_agent_ids(session) if accounts else []
    return _out(
        end_user,
        await service.session_count(user_id, agent_ids=principal.agent_scope),
        item.get("agent_ids"),
        item.get("agent_names"),
        key_names.get(end_user.api_key_id or "", ""),
        accounts.get(user_id),
        inherited_agents,
        cancellations.get(user_id),
    )


@router.post(
    "/{user_id}/ban",
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def ban_user(
    user_id: str, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, bool]:
    service = EndUserService(session)
    await service.ensure_visible(user_id, principal.agent_scope)
    account = await session.get(EndUserAccount, user_id)
    if account is None:
        raise ServiceError("该用户没有登录账号", 400)
    if account.status == end_user_accounts.ACCOUNT_CANCELLED:
        raise ServiceError("账号已注销，不能封禁", 409)
    account.status = end_user_accounts.ACCOUNT_DISABLED
    await end_user_accounts.revoke_all_tokens(session, user_id)
    await session.commit()
    return {"ok": True}


@router.post(
    "/{user_id}/unban",
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def unban_user(
    user_id: str, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, bool]:
    service = EndUserService(session)
    await service.ensure_visible(user_id, principal.agent_scope)
    account = await session.get(EndUserAccount, user_id)
    if account is None:
        raise ServiceError("该用户没有登录账号", 400)
    if account.status == end_user_accounts.ACCOUNT_CANCELLED:
        raise ServiceError("账号已注销，无法解封", 409)
    account.status = end_user_accounts.ACCOUNT_ACTIVE
    await session.commit()
    return {"ok": True}


@router.get(
    "/{user_id}/memory",
    response_model=EndUserMemoryOut,
    dependencies=[Depends(require_permission("enduser:view"))],
)
async def get_user_memory(
    user_id: str, session: SessionDep, principal: CurrentPrincipal
) -> EndUserMemoryOut:
    user = await EndUserService(session).ensure_visible(user_id, principal.agent_scope)
    items = await load_active_items(session, user.id)
    updated_at = user.updated_at
    if items:
        updated_at = max(updated_at, max(item.updated_at for item in items))
    return EndUserMemoryOut(
        user_id=user.id,
        basic_info=[
            EndUserMemoryInfoItem(**item) for item in memory_info_items(user.basic_info)
        ],
        profile_items=[
            EndUserMemoryItem(
                id=item.id,
                content=item.content,
                category=item.category,
                created_at=item.created_at,
                updated_at=item.updated_at,
            )
            for item in items
        ],
        profile_text=render_items_text(items) or (user.profile or ""),
        updated_at=updated_at,
    )


@router.delete(
    "/{user_id}/memory/info/{field}",
    response_model=EndUserMemoryInfoDelete,
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def delete_user_memory_info(
    user_id: str,
    field: str,
    session: SessionDep,
    principal: CurrentPrincipal,
    value: str | None = Query(None, description="列表字段时可只删一个值"),
) -> EndUserMemoryInfoDelete:
    user = await EndUserService(session).ensure_visible(user_id, principal.agent_scope)
    info, removed = delete_info_field(session, user, field, value)
    await session.commit()
    return EndUserMemoryInfoDelete(
        field=field,
        removed=removed,
        basic_info=[EndUserMemoryInfoItem(**item) for item in memory_info_items(info)],
    )


@router.delete(
    "/{user_id}/memory/profile/{memory_id}",
    response_model=EndUserMemoryDelete,
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def delete_user_profile_memory(
    user_id: str,
    memory_id: str,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> EndUserMemoryDelete:
    user = await EndUserService(session).ensure_visible(user_id, principal.agent_scope)
    deleted, profile_text = await delete_profile_item(session, user.id, memory_id)
    await session.commit()
    return EndUserMemoryDelete(
        deleted=deleted,
        memory_id=memory_id,
        profile_text=profile_text,
    )


@router.delete(
    "/{user_id}/memory",
    response_model=EndUserMemoryClear,
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def clear_user_memory(
    user_id: str, session: SessionDep, principal: CurrentPrincipal
) -> EndUserMemoryClear:
    user = await EndUserService(session).ensure_visible(user_id, principal.agent_scope)
    await clear_memory(session, user)
    await session.commit()
    return EndUserMemoryClear(user_id=user.id)


@router.delete(
    "/{user_id}", dependencies=[Depends(require_permission("enduser:manage"))]
)
async def delete_user(
    user_id: str, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, bool]:
    service = EndUserService(session)
    await service.ensure_visible(user_id, principal.agent_scope)
    await service.delete(user_id)
    await session.commit()
    return {"ok": True}

def _user_binding_out(binding, enterprise: Enterprise) -> EnterpriseBindingOut:
    return EnterpriseBindingOut(
        id=binding.id,
        user_id=binding.user_id,
        enterprise_id=binding.enterprise_id,
        enterprise_name=enterprise.name,
        role=binding.role or "",
        department=binding.department or "",
        contact_info=dict(binding.contact_info or {}),
        is_primary=bool(binding.is_primary),
        source=binding.source or "",
        created_at=binding.created_at,
        updated_at=binding.updated_at,
    )


@router.get(
    "/{user_id}/enterprises",
    response_model=EnterpriseBindingList,
    dependencies=[Depends(require_permission("enduser:view"))],
)
async def list_end_user_enterprises(
    user_id: str, session: SessionDep, principal: CurrentPrincipal
) -> EnterpriseBindingList:
    user = await EndUserService(session).ensure_visible(user_id, principal.agent_scope)
    rows = await list_user_enterprises(session, user.id)
    items = [_user_binding_out(binding, enterprise) for binding, enterprise in rows]
    return EnterpriseBindingList(items=items, total=len(items))


@router.post(
    "/{user_id}/enterprises",
    response_model=EnterpriseBindingOut,
    dependencies=[Depends(require_permission("enduser:manage"))],
)
async def add_end_user_enterprise(
    user_id: str,
    payload: EndUserEnterpriseCreate,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> EnterpriseBindingOut:
    user = await EndUserService(session).ensure_visible(user_id, principal.agent_scope)
    enterprise = await verify_enterprise_access(session, payload.enterprise_id)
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
    return _user_binding_out(binding, enterprise)
