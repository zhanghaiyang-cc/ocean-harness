"""对外开放的敏感信息揭示接口。"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import Field

from app.api.deps import SessionDep
from app.api.open.deps import ApiKeyContext, get_api_key_context_auth_only
from app.api.open.schemas import CamelModel
from app.services import vault as vault_service
from app.services.account_scope import find_request_user

router = APIRouter(tags=["Vault"])

_QUERY_OPENAPI = {"x-requires-agent": False, "x-requires-role": False}
ERROR_RESPONSES = {
    400: {"description": "请求参数错误"},
    401: {"description": "API Key 缺失、无效或已吊销"},
    503: {"description": "加密密钥未配置"},
}


class OpenVaultRevealRequest(CamelModel):
    user_id: str = Field(min_length=1, max_length=64, description="业务方用户唯一标识")
    vault_ids: list[str] = Field(
        min_length=1, max_length=20, description="vault ID 列表（1-20 个）"
    )
    mask_only: bool = Field(
        default=False,
        description="只取掩码（如 138****8000），不解密、不记揭示次数；客户端展示用",
    )


def _item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "vaultId": item["vault_id"],
        "sort": item["sort"],
        "mask": item["mask"],
        "value": item["value"],
        "revealed": item["revealed"],
    }


@router.post(
    "/vault/reveal",
    operation_id="openRevealVaultValues",
    summary="按权限揭示敏感信息明文",
    description=(
        "请求体给出 userId 与 vaultIds（1-20）。同一 API Key 且同一用户才能拿到明文，"
        "否则只返回掩码。maskOnly=true 时只返回掩码、不返回明文也不记揭示次数。"
        "不存在的 ID 返回空 sort/mask 且 revealed=false。"
    ),
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def reveal_vault(
    payload: OpenVaultRevealRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context_auth_only)],
):
    user = await find_request_user(session, ctx, payload.user_id)
    try:
        items = await vault_service.reveal(
            session,
            payload.vault_ids,
            owner_id=user.id if user else None,
            api_key_id=ctx.api_key_id,
            mask_only=payload.mask_only,
        )
    except vault_service.VaultKeyMissing:
        return JSONResponse(status_code=503, content={"error": "VAULT_KEY_MISSING"})
    except vault_service.VaultDecryptError:
        return JSONResponse(status_code=503, content={"error": "VAULT_KEY_MISSING"})
    if not payload.mask_only:
        await session.commit()
    return {"items": [_item(item) for item in items]}