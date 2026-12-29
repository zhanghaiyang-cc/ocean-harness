from __future__ import annotations

from typing import Annotated
from urllib.parse import unquote

from fastapi import APIRouter, Depends

from app.api.deps import SessionDep
from app.api.open.deps import ApiKeyContext, get_api_key_context_auth_only
from app.api.open.schemas import (
    OpenFileSignItem,
    OpenFileSignRequest,
    OpenFileSignResponse,
)
from app.core.config import settings
from app.core.errors import ServiceError
from app.services.account_scope import find_request_user
from app.services.attachments import sign

router = APIRouter(tags=["File"])

_QUERY_OPENAPI = {"x-requires-agent": False, "x-requires-role": False}
ERROR_RESPONSES = {
    400: {"description": "请求参数错误或文件不属于当前用户"},
    401: {"description": "API Key 缺失、无效或已吊销"},
    404: {"description": "用户不存在"},
    422: {"description": "字段校验失败"},
}


@router.post(
    "/files/sign",
    response_model=OpenFileSignResponse,
    operation_id="openSignFileUrls",
    summary="重新签发 OSS 文件链接",
    description=(
        "私有桶签名链接会过期（默认 10 分钟）。客户端在打开、下载文件前，"
        "可带上对象 key 调用本接口换取新的签名 URL。"
        "只能签发该 API Key 下指定 userId 命名空间内的文件。"
    ),
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def sign_files(
    payload: OpenFileSignRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context_auth_only)],
) -> OpenFileSignResponse:
    if not payload.keys:
        return OpenFileSignResponse(items=[])
    user = await find_request_user(session, ctx, payload.user_id)
    if user is None:
        raise ServiceError("用户不存在", 404)
    prefix = f"{user.id}/"
    items: list[OpenFileSignItem] = []
    for raw in payload.keys:
        key = unquote(str(raw or "").strip()).lstrip("/")
        if (
            not key.startswith(prefix)
            or ".." in key.split("/")
            or len(key) > settings.oss_key_max_chars
        ):
            raise ServiceError("文件不属于当前用户", 400)
        signed = sign({"key": key})
        items.append(
            OpenFileSignItem(
                key=key,
                url=str(signed.get("url") or ""),
                expires_at=signed.get("expires_at"),
            )
        )
    return OpenFileSignResponse(items=items)