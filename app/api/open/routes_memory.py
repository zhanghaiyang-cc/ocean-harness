from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SessionDep
from app.api.open.deps import ApiKeyContext, get_api_key_context
from app.api.open.schemas import (
    OpenMemoryClear,
    OpenMemoryDelete,
    OpenMemoryInfoDelete,
    OpenMemoryInfoItem,
    OpenMemoryProfileItem,
    OpenUserMemory,
)
from app.core.errors import ServiceError
from app.models.end_user import EndUser
from app.services.account_scope import find_request_user
from app.services.external_users import MAX_EXTERNAL_USER_ID_LENGTH
from app.services.user_memory import (
    clear_memory,
    delete_info_field,
    delete_profile_item,
    load_active_items,
    memory_info_items,
    render_items_text,
)

router = APIRouter(tags=["Memory"])

_QUERY_OPENAPI = {"x-requires-agent": False, "x-requires-role": False}
ERROR_RESPONSES = {
    400: {"description": "字段或参数错误"},
    401: {"description": "API Key 缺失、无效或已吊销"},
    403: {"description": "接口未授权"},
    404: {"description": "用户或记忆条目不存在"},
}


def _external_user_id(user_id: str) -> str:
    value = (user_id or "").strip()
    if not value or len(value) > MAX_EXTERNAL_USER_ID_LENGTH:
        raise ServiceError("userId is invalid", 400)
    return value


async def _load_user(
    session: AsyncSession, ctx: ApiKeyContext, external_id: str
) -> EndUser:
    user = await find_request_user(session, ctx, external_id)
    if user is None:
        raise ServiceError("user not found", 404)
    return user


def _info_items(info: dict | None) -> list[OpenMemoryInfoItem]:
    return [OpenMemoryInfoItem(**item) for item in memory_info_items(info)]


@router.get(
    "/users/{userId}/memory",
    response_model=OpenUserMemory,
    operation_id="openGetUserMemory",
    summary="查看用户记忆",
    description="返回该 API Key 下指定用户的非空 basicInfo、profile 条目与 profileText。",
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def get_user_memory(
    userId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenUserMemory:
    external_id = _external_user_id(userId)
    user = await _load_user(session, ctx, external_id)
    items = await load_active_items(session, user.id)
    updated_at = user.updated_at
    if items:
        updated_at = max(updated_at, max(item.updated_at for item in items))
    return OpenUserMemory(
        user_id=external_id,
        basic_info=_info_items(user.basic_info),
        profile_items=[
            OpenMemoryProfileItem(
                id=item.id,
                content=item.content,
                created_at=item.created_at,
                updated_at=item.updated_at,
            )
            for item in items
        ],
        profile_text=render_items_text(items) or (user.profile or ""),
        updated_at=updated_at,
    )


@router.delete(
    "/users/{userId}/memory/info/{field}",
    response_model=OpenMemoryInfoDelete,
    operation_id="openDeleteUserMemoryInfo",
    summary="删除用户某类基础信息",
    description="标量字段清空；列表字段传 value 只删该值，不传则清空整个列表。",
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def delete_user_memory_info(
    userId: str,
    field: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    value: str | None = Query(None, description="列表字段时可只删一个值"),
) -> OpenMemoryInfoDelete:
    external_id = _external_user_id(userId)
    user = await _load_user(session, ctx, external_id)
    info, removed = delete_info_field(session, user, field, value)
    await session.commit()
    return OpenMemoryInfoDelete(
        field=field,
        removed=removed,
        basic_info=_info_items(info),
    )


@router.delete(
    "/users/{userId}/memory/profile/{memoryId}",
    response_model=OpenMemoryDelete,
    operation_id="openDeleteUserProfileMemory",
    summary="删除一条用户画像约束",
    description="按条目 ID 软删除；已删除的条目重复删除返回 deleted=false。",
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def delete_user_profile_memory(
    userId: str,
    memoryId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenMemoryDelete:
    external_id = _external_user_id(userId)
    user = await _load_user(session, ctx, external_id)
    memory_id = (memoryId or "").strip()
    if not memory_id:
        raise ServiceError("memoryId is required", 400)
    deleted, profile_text = await delete_profile_item(session, user.id, memory_id)
    await session.commit()
    return OpenMemoryDelete(
        deleted=deleted,
        memory_id=memory_id,
        profile_text=profile_text,
    )


@router.delete(
    "/users/{userId}/memory",
    response_model=OpenMemoryClear,
    operation_id="openClearUserMemory",
    summary="清空用户全部记忆",
    description="清空基本信息与画像条目，保留内部溯源信息；重复调用同样成功。",
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def clear_user_memory(
    userId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenMemoryClear:
    external_id = _external_user_id(userId)
    user = await _load_user(session, ctx, external_id)
    await clear_memory(session, user)
    await session.commit()
    return OpenMemoryClear(user_id=external_id)