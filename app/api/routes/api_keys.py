from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from app.api.deps import CurrentUser, SessionDep, require_superuser
from app.core.config import settings
from app.schemas import (
    ApiKeyCreate,
    ApiKeyCreatedOut,
    ApiKeyList,
    ApiKeyOut,
    ApiKeyUpdate,
)
from app.services import account_default_key
from app.services.api_docs import build_api_docs
from app.services.api_keys import (
    ApiKeyService,
    validate_a2a_scenario_grants,
    validate_permissions,
    validate_relay_provider_keys,
)
from app.services.knowledge import validate_kb_grants
from app.services.mcp_groups import validate_grants
from app.services.skills import validate_skill_grants

router = APIRouter(
    prefix="/api-keys",
    tags=["api-keys"],
    dependencies=[Depends(require_superuser)],
)


def _operations(request: Request) -> list[dict[str, Any]]:
    return build_api_docs(request.app, prefix=settings.open_api_prefix)["operations"]


def _drop_public_operations(
    allowed_operations: list[str], operations: list[dict[str, Any]]
) -> list[str]:
    # 无需 API Key 的公开接口不参与授权；旧客户端勾选过的历史值在保存时静默剔除。
    public_ids = {
        item["operationId"]
        for item in operations
        if item.get("authScheme") == "none"
    }
    return [item for item in allowed_operations if item not in public_ids]


@router.get("", response_model=ApiKeyList)
async def list_api_keys(
    session: SessionDep,
    _user: CurrentUser,
    keyword: str = "",
    offset: int = 0,
    limit: int = 20,
) -> ApiKeyList:
    default_key, source = await account_default_key.find_default_key(session)
    default_id = default_key.id if default_key else None
    rows, total = await ApiKeyService(session).list(
        keyword=keyword, offset=offset, limit=limit, default_key_id=default_id
    )
    return ApiKeyList(
        items=[ApiKeyOut.model_validate(row) for row in rows],
        total=total,
        default_key_id=default_id,
        default_key_source=source,
    )


@router.post("", response_model=ApiKeyCreatedOut)
async def create_api_key(
    payload: ApiKeyCreate,
    request: Request,
    session: SessionDep,
    user: CurrentUser,
) -> ApiKeyCreatedOut:
    operations = _operations(request)
    allowed_operations = _drop_public_operations(payload.allowed_operations, operations)
    await validate_permissions(
        session,
        allowed_operations=allowed_operations,
        allowed_agent_ids=payload.allowed_agent_ids,
        allowed_scenario_ids=payload.allowed_scenario_ids,
        operations=operations,
    )
    await validate_relay_provider_keys(session, payload.allowed_provider_keys)
    await validate_grants(session, payload.allowed_mcp_tool_ids)
    await validate_skill_grants(session, payload.allowed_skill_ids)
    await validate_kb_grants(session, payload.allowed_knowledge_base_ids)
    await validate_a2a_scenario_grants(session, payload.allowed_a2a_scenario_ids)
    key, plaintext = await ApiKeyService(session).create(
        allowed_mcp_tool_ids=payload.allowed_mcp_tool_ids,
        allowed_skill_ids=payload.allowed_skill_ids,
        allowed_knowledge_base_ids=payload.allowed_knowledge_base_ids,
        allowed_a2a_scenario_ids=payload.allowed_a2a_scenario_ids,
        name=payload.name,
        allowed_operations=allowed_operations,
        allowed_agent_ids=payload.allowed_agent_ids,
        allowed_scenario_ids=payload.allowed_scenario_ids,
        allowed_provider_keys=payload.allowed_provider_keys,
        created_by=user.id,
        agent_daily_token_limit=payload.agent_daily_token_limit,
        relay_daily_token_limit=payload.relay_daily_token_limit,
        can_control_reasoning=payload.can_control_reasoning,
        workstation_enabled=payload.workstation_enabled,
    )
    await session.commit()
    return ApiKeyCreatedOut(**ApiKeyOut.model_validate(key).model_dump(), key=plaintext)


@router.put("/{key_id}", response_model=ApiKeyOut)
async def update_api_key(
    key_id: str,
    payload: ApiKeyUpdate,
    request: Request,
    session: SessionDep,
    user: CurrentUser,
) -> ApiKeyOut:
    service = ApiKeyService(session)
    key = await service.get(key_id)
    data = payload.model_dump(exclude_unset=True)

    permission_fields = {
        "allowed_operations",
        "allowed_agent_ids",
        "allowed_scenario_ids",
        "allowed_provider_keys",
    }
    operations = _operations(request)
    if permission_fields & data.keys():
        if data.get("allowed_operations") is not None:
            data["allowed_operations"] = _drop_public_operations(
                data["allowed_operations"], operations
            )
        await validate_permissions(
            session,
            allowed_operations=_drop_public_operations(
                data.get("allowed_operations", key.allowed_operations) or [],
                operations,
            ),
            allowed_agent_ids=data.get("allowed_agent_ids", key.allowed_agent_ids) or [],
            allowed_scenario_ids=data.get("allowed_scenario_ids", key.allowed_scenario_ids)
            or [],
            operations=operations,
        )
    if "allowed_provider_keys" in data:
        await validate_relay_provider_keys(
            session, data.get("allowed_provider_keys") or []
        )

    await validate_grants(session, data.get("allowed_mcp_tool_ids"), key.allowed_mcp_tool_ids)
    if "allowed_skill_ids" in data:
        await validate_skill_grants(session, data.get("allowed_skill_ids"))
    if "allowed_knowledge_base_ids" in data:
        await validate_kb_grants(session, data.get("allowed_knowledge_base_ids"))
    if "allowed_a2a_scenario_ids" in data:
        await validate_a2a_scenario_grants(session, data.get("allowed_a2a_scenario_ids"))
    key = await service.update(key_id, data)
    if key.is_system_default:
        await account_default_key.record_default_key_update(session, user.id)
    await session.commit()
    return ApiKeyOut.model_validate(key)


@router.post("/{key_id}/rotate", response_model=ApiKeyCreatedOut)
async def rotate_api_key(
    key_id: str, session: SessionDep, _user: CurrentUser
) -> ApiKeyCreatedOut:
    key, plaintext = await ApiKeyService(session).rotate(key_id)
    await session.commit()
    return ApiKeyCreatedOut(**ApiKeyOut.model_validate(key).model_dump(), key=plaintext)


@router.delete("/{key_id}")
async def delete_api_key(
    key_id: str, session: SessionDep, _user: CurrentUser
) -> dict[str, bool]:
    await ApiKeyService(session).delete(key_id)
    await session.commit()
    return {"ok": True}


@router.post("/{key_id}/revoke", response_model=ApiKeyOut)
async def revoke_api_key(
    key_id: str, session: SessionDep, _user: CurrentUser
) -> ApiKeyOut:
    key = await ApiKeyService(session).revoke(key_id)
    await session.commit()
    return ApiKeyOut.model_validate(key)


@router.post("/{key_id}/activate", response_model=ApiKeyOut)
async def activate_api_key(
    key_id: str, session: SessionDep, _user: CurrentUser
) -> ApiKeyOut:
    key = await ApiKeyService(session).activate(key_id)
    await session.commit()
    return ApiKeyOut.model_validate(key)