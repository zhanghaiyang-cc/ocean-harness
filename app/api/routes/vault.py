"""后台敏感信息掩码与揭示接口。"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.api.deps import (
    CurrentPrincipal,
    SessionDep,
    require_permission,
)
from app.services import vault as vault_service

router = APIRouter(prefix="/vault", tags=["vault"])


class VaultIdsRequest(BaseModel):
    vault_ids: list[str] = Field(min_length=1, max_length=20)


def _mask_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "vault_id": item["vault_id"],
        "sort": item["sort"],
        "mask": item["mask"],
        "found": item["found"],
    }


def _reveal_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "vault_id": item["vault_id"],
        "sort": item["sort"],
        "mask": item["mask"],
        "value": item["value"],
        "revealed": item["revealed"],
    }


@router.post("/masks")
async def vault_masks(
    payload: VaultIdsRequest,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> dict[str, Any]:
    items = await vault_service.masks(session, payload.vault_ids)
    return {"items": [_mask_item(item) for item in items]}


@router.post("/reveal")
async def vault_reveal(
    payload: VaultIdsRequest,
    session: SessionDep,
    principal: Annotated[CurrentPrincipal, Depends(require_permission("vault:reveal"))],
):
    try:
        items = await vault_service.reveal(
            session,
            payload.vault_ids,
            owner_id=None,
            api_key_id=None,
            allow_all=True,
        )
    except vault_service.VaultKeyMissing:
        return JSONResponse(status_code=503, content={"error": "VAULT_KEY_MISSING"})
    except vault_service.VaultDecryptError:
        return JSONResponse(status_code=503, content={"error": "VAULT_KEY_MISSING"})
    await session.commit()
    return {"items": [_reveal_item(item) for item in items]}