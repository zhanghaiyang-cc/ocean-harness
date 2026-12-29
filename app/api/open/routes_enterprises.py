from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import SessionDep
from app.api.open.deps import ApiKeyContext, get_api_key_context
from app.api.open.schemas import (
    OpenEnterpriseBindingDelete,
    OpenEnterpriseBindingIn,
    OpenEnterpriseBindingOut,
    OpenEnterpriseInitRequest,
    OpenEnterpriseInitResponse,
    OpenEnterpriseOut,
    OpenUserEnterpriseList,
)
from app.core.errors import ServiceError
from app.models.end_user import EndUser, Enterprise
from app.services.account_scope import ensure_request_user, find_request_user
from app.services.enterprises import (
    create_enterprise,
    delete_binding,
    ensure_binding,
    enterprise_public,
    get_binding,
    list_user_enterprises,
    verify_enterprise_access,
)

router = APIRouter(tags=["Enterprise"])

_OPENAPI = {"x-requires-agent": False, "x-requires-role": False}
ERROR_RESPONSES = {
    400: {"description": "字段或参数错误"},
    401: {"description": "API Key 缺失、无效或已吊销"},
    403: {"description": "接口未授权"},
    404: {"description": "企业或联系人不存在"},
    409: {"description": "绑定冲突"},
}


def _external_user_id(user_id: str) -> str:
    value = (user_id or "").strip()
    if not value or len(value) > 64:
        raise ServiceError("userId is invalid", 400)
    return value


def _enterprise_out(enterprise: Enterprise) -> OpenEnterpriseOut:
    data = enterprise_public(enterprise)
    return OpenEnterpriseOut(
        enterprise_id=data["id"],
        external_id=data["external_ref"],
        name=data["name"],
        industry=data["industry"],
        scale=data["scale"],
        location=data["location"],
        website=data["website"],
        description=data["description"],
    )


def _binding_out(
    enterprise: Enterprise, *, role: str, department: str, contact_info: dict, is_primary: bool
) -> OpenEnterpriseBindingOut:
    return OpenEnterpriseBindingOut(
        enterprise_id=enterprise.id,
        enterprise_name=enterprise.name,
        role=role,
        department=department,
        contact_info=dict(contact_info or {}),
        is_primary=is_primary,
    )


async def _load_contact(
    session: SessionDep, ctx: ApiKeyContext, user_id: str, *, create: bool
) -> EndUser | None:
    if create:
        return await ensure_request_user(session, ctx, user_id)
    return await find_request_user(session, ctx, user_id)


@router.post(
    "/enterprises/init",
    response_model=OpenEnterpriseInitResponse,
    operation_id="openInitEnterprise",
    summary="初始化联系人与企业绑定",
    description=(
        "在开始会话前创建或选择企业，并把业务方联系人（userId）绑定到该企业，"
        "同时写入其在该企业中的角色、部门与联系方式。幂等：重复调用更新已有绑定，"
        "企业按 externalId 或名称在当前 API Key 作用域内复用。"
    ),
    openapi_extra=_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def init_enterprise(
    payload: OpenEnterpriseInitRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenEnterpriseInitResponse:
    external_id = _external_user_id(payload.user_id)
    enterprise_id = (payload.enterprise_id or "").strip()
    if not enterprise_id and payload.enterprise is None:
        raise ServiceError("enterprise_id or enterprise is required", 400)
    user = await ensure_request_user(session, ctx, external_id)
    if enterprise_id:
        enterprise = await verify_enterprise_access(
            session, enterprise_id, end_user=user
        )
        if enterprise.api_key_id != (user.api_key_id or None):
            raise ServiceError("enterprise not found", 404)
    else:
        data = payload.enterprise.model_dump() if payload.enterprise else {}
        if not (data.get("name") or "").strip():
            raise ServiceError("enterprise.name is required", 400)
        if data.get("external_id"):
            data["external_ref"] = data.pop("external_id")
        enterprise, _created = await create_enterprise(
            session, data, api_key_id=user.api_key_id or ""
        )
    binding = await ensure_binding(
        session,
        user,
        enterprise,
        role=payload.role,
        department=payload.department,
        contact_info=dict(payload.contact_info or {}),
        is_primary=payload.is_primary,
        source="init_api",
    )
    await session.commit()
    return OpenEnterpriseInitResponse(
        user_id=external_id,
        enterprise=_enterprise_out(enterprise),
        binding=OpenEnterpriseBindingOut(
            id=binding.id,
            enterprise_id=enterprise.id,
            enterprise_name=enterprise.name,
            role=binding.role or "",
            department=binding.department or "",
            contact_info=dict(binding.contact_info or {}),
            is_primary=bool(binding.is_primary),
        ),
    )


@router.get(
    "/users/{userId}/enterprises",
    response_model=OpenUserEnterpriseList,
    operation_id="openListUserEnterprises",
    summary="查询联系人绑定的企业",
    description="返回该 API Key 下指定业务 userId 绑定的企业列表及各自角色；用户不存在返回空列表。",
    openapi_extra=_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def list_user_enterprises_open(
    userId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenUserEnterpriseList:
    external_id = _external_user_id(userId)
    user = await find_request_user(session, ctx, external_id)
    if user is None:
        return OpenUserEnterpriseList(user_id=external_id, items=[])
    rows = await list_user_enterprises(session, user.id)
    return OpenUserEnterpriseList(
        user_id=external_id,
        items=[
            OpenEnterpriseBindingOut(
                id=binding.id,
                enterprise_id=enterprise.id,
                enterprise_name=enterprise.name,
                role=binding.role or "",
                department=binding.department or "",
                contact_info=dict(binding.contact_info or {}),
                is_primary=bool(binding.is_primary),
            )
            for binding, enterprise in rows
        ],
    )


@router.post(
    "/enterprises/{enterpriseId}/bindings",
    response_model=OpenEnterpriseBindingOut,
    operation_id="openBindUserEnterprise",
    summary="为联系人绑定企业并设置角色",
    description="把业务 userId 绑定到指定 enterpriseId，写入或更新该联系人在企业中的角色、部门与联系方式。",
    openapi_extra=_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def bind_user_enterprise(
    enterpriseId: str,
    payload: OpenEnterpriseBindingIn,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenEnterpriseBindingOut:
    external_id = _external_user_id(payload.user_id)
    user = await ensure_request_user(session, ctx, external_id)
    enterprise = await verify_enterprise_access(session, enterpriseId, end_user=user)
    if enterprise.api_key_id != (user.api_key_id or None):
        raise ServiceError("enterprise not found", 404)
    binding = await ensure_binding(
        session,
        user,
        enterprise,
        role=payload.role,
        department=payload.department,
        contact_info=dict(payload.contact_info or {}),
        is_primary=payload.is_primary,
        source="init_api",
    )
    await session.commit()
    return OpenEnterpriseBindingOut(
        id=binding.id,
        enterprise_id=enterprise.id,
        enterprise_name=enterprise.name,
        role=binding.role or "",
        department=binding.department or "",
        contact_info=dict(binding.contact_info or {}),
        is_primary=bool(binding.is_primary),
    )


@router.delete(
    "/enterprises/{enterpriseId}/bindings/{userId}",
    response_model=OpenEnterpriseBindingDelete,
    operation_id="openUnbindUserEnterprise",
    summary="解除联系人与企业的绑定",
    description="删除业务 userId 与 enterpriseId 的绑定关系；重复解绑同样成功。",
    openapi_extra=_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def unbind_user_enterprise(
    enterpriseId: str,
    userId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenEnterpriseBindingDelete:
    external_id = _external_user_id(userId)
    user = await find_request_user(session, ctx, external_id)
    enterprise = await verify_enterprise_access(session, enterpriseId, end_user=user)
    if user is None:
        return OpenEnterpriseBindingDelete(
            deleted=False, user_id=external_id, enterprise_id=enterpriseId
        )
    binding = await get_binding(session, user.id, enterprise.id)
    if binding is None:
        return OpenEnterpriseBindingDelete(
            deleted=False, user_id=external_id, enterprise_id=enterpriseId
        )
    await delete_binding(session, binding)
    await session.commit()
    return OpenEnterpriseBindingDelete(
        deleted=True, user_id=external_id, enterprise_id=enterpriseId
    )
