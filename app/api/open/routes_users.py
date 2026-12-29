from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import SessionDep
from app.api.open.deps import ApiKeyContext, get_api_key_context
from app.api.open.schemas import OpenUserResolveRequest, OpenUserResolveResponse
from app.core.errors import ServiceError
from app.services.end_user_ids import ensure_external_user, normalize_external_ref

router = APIRouter(tags=["User"])

_USER_OPENAPI = {"x-requires-agent": False, "x-requires-role": False}
ERROR_RESPONSES = {
    400: {"description": "userId 为空、超长或含控制字符"},
    401: {"description": "API Key 缺失、无效或已吊销"},
    403: {"description": "接口未授权"},
    503: {"description": "服务端未配置用户 ID 哈希密钥"},
}


@router.post(
    "/agent/users/resolve",
    response_model=OpenUserResolveResponse,
    operation_id="openResolveUser",
    summary="解析业务用户 ID 为当前 API Key 下的 end_user ID",
    description=(
        "按 X-API-Key 的映射作用域把业务 userId 解析为内部 endUserId；"
        "首次出现会自动创建。不同 API Key 下同一 userId 会得到不同 endUserId。"
    ),
    openapi_extra=_USER_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def resolve_open_user(
    payload: OpenUserResolveRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenUserResolveResponse:
    normalized = normalize_external_ref(payload.user_id)
    if ctx.account_user_id:
        if normalized != ctx.account_user_id:
            raise ServiceError("userId does not match current account", 403)
        return OpenUserResolveResponse(
            user_id=normalized,
            end_user_id=ctx.account_user_id,
            created=False,
            api_key_id=ctx.api_key_id,
        )
    user, created = await ensure_external_user(
        session, api_key_id=ctx.api_key_id, external_user_id=normalized
    )
    await session.commit()
    return OpenUserResolveResponse(
        user_id=normalized,
        end_user_id=user.id,
        created=created,
        api_key_id=ctx.api_key_id,
    )
