from fastapi import APIRouter, Depends

from app.api.deps import CurrentPrincipal, SessionDep, require_superuser
from app.core.permissions import SCOPE_REQUIRED, catalog
from app.models.user import AdminUser
from app.schemas import (
    AdminPasswordReset,
    AdminUserCreate,
    AdminUserList,
    AdminUserOut,
    AdminUserUpdate,
    PermissionCatalogOut,
    PermissionGroupOut,
)
from app.services.admin_users import AdminUserService

router = APIRouter(
    prefix="/admin-users",
    tags=["admin-users"],
    dependencies=[Depends(require_superuser)],
)


def _out(user: AdminUser, permissions: list[str], agent_ids: list[str]) -> AdminUserOut:
    return AdminUserOut(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        role=user.role,
        is_superuser=user.is_superuser,
        is_active=user.is_active,
        permissions=permissions,
        agent_ids=agent_ids,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


@router.get("", response_model=AdminUserList)
async def list_admin_users(
    session: SessionDep,
    keyword: str = "",
    offset: int = 0,
    limit: int = 20,
) -> AdminUserList:
    service = AdminUserService(session)
    users, total = await service.list(keyword=keyword, offset=offset, limit=limit)
    described = await service.describe_many(users)
    return AdminUserList(
        items=[_out(user, permissions, agent_ids) for user, permissions, agent_ids in described],
        total=total,
    )


@router.get("/permissions", response_model=PermissionCatalogOut)
async def permission_catalog() -> PermissionCatalogOut:
    return PermissionCatalogOut(
        items=[PermissionGroupOut(**group) for group in catalog()],
        scope_required=sorted(SCOPE_REQUIRED),
    )


@router.post("", response_model=AdminUserOut)
async def create_admin_user(
    payload: AdminUserCreate, session: SessionDep
) -> AdminUserOut:
    service = AdminUserService(session)
    user, permissions, agent_ids = await service.create(
        username=payload.username,
        password=payload.password,
        display_name=payload.display_name,
        is_active=payload.is_active,
        is_superuser=payload.is_superuser,
        permissions=payload.permissions,
        agent_ids=payload.agent_ids,
    )
    await session.commit()
    return _out(user, permissions, agent_ids)


@router.put("/{user_id}", response_model=AdminUserOut)
async def update_admin_user(
    user_id: int,
    payload: AdminUserUpdate,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> AdminUserOut:
    service = AdminUserService(session)
    user, permissions, agent_ids = await service.update(
        user_id,
        current_user_id=principal.user.id,
        display_name=payload.display_name,
        is_active=payload.is_active,
        is_superuser=payload.is_superuser,
        permissions=payload.permissions,
        agent_ids=payload.agent_ids,
    )
    await session.commit()
    return _out(user, permissions, agent_ids)


@router.delete("/{user_id}")
async def delete_admin_user(
    user_id: int, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, bool]:
    await AdminUserService(session).delete(user_id, current_user_id=principal.user.id)
    await session.commit()
    return {"ok": True}


@router.post("/{user_id}/reset-password")
async def reset_admin_password(
    user_id: int, payload: AdminPasswordReset, session: SessionDep
) -> dict[str, bool]:
    await AdminUserService(session).reset_password(user_id, payload.new_password)
    await session.commit()
    return {"ok": True}