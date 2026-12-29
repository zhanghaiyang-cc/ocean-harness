import json
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from app.api.deps import (
    CurrentPrincipal,
    CurrentUser,
    SessionDep,
    ensure_scenario_in_scope,
    require_any_permission,
    require_permission,
    require_superuser,
)
from app.api.sse import HEARTBEAT, HEARTBEAT_FRAME, with_heartbeat
from app.core import llm_registry, model_prices
from app.core.config import settings
from app.core.errors import ServiceError
from app.models.agent import AgentScenario
from app.schemas import (
    LlmBindingCreate,
    LlmBindingList,
    LlmBindingOut,
    LlmBindingUpdate,
    LlmDebugChatRequest,
    LlmModelPriceOut,
    LlmProviderCreate,
    LlmProviderList,
    LlmProviderOut,
    LlmProviderTestOut,
    LlmProviderTestRequest,
    LlmProviderToggle,
    LlmProviderUpdate,
)
from app.services.llm_config import LlmConfigService
from app.services.llm_debug import prepare_debug_chat, stream_debug_chat

router = APIRouter(prefix="/llm", tags=["llm"])

PROVIDER_READ = ("model:view", "plugin:view", "knowledge:view", "agent:view")
ROUTING_READ = ("model:view", "plugin:view", "knowledge:view", "agent:view")
BINDING_READ = ("model:view", "plugin:view")
SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _sse(event: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {payload}\n\n"


def _binding_permission(call_point: str, scenario_id: str) -> str:
    if call_point.startswith("plugin:") and not scenario_id:
        return "plugin:manage"
    return "model:assign"


async def _visible_scenario_ids(session, agent_scope: frozenset[str]) -> set[str]:
    if not agent_scope:
        return set()
    rows = (
        await session.execute(
            select(AgentScenario.id).where(AgentScenario.agent_id.in_(agent_scope))
        )
    ).scalars().all()
    return set(rows)


async def _ensure_binding_write(
    session, principal: CurrentPrincipal, call_point: str, scenario_id: str
) -> None:
    key = _binding_permission(call_point, scenario_id)
    if not principal.can(key):
        raise ServiceError("无权限执行该操作", 403)
    if scenario_id:
        await ensure_scenario_in_scope(session, principal, scenario_id)


@router.get(
    "/providers",
    response_model=LlmProviderList,
    dependencies=[Depends(require_any_permission(*PROVIDER_READ))],
)
async def list_providers(session: SessionDep, _user: CurrentUser) -> LlmProviderList:
    items = await LlmConfigService(session).list_providers()
    return LlmProviderList(
        items=[LlmProviderOut.model_validate(item) for item in items], total=len(items)
    )


@router.post(
    "/providers",
    response_model=LlmProviderOut,
    dependencies=[Depends(require_permission("model:manage"))],
)
async def create_provider(
    payload: LlmProviderCreate, session: SessionDep, _user: CurrentUser
) -> LlmProviderOut:
    data = await LlmConfigService(session).create_provider(payload.model_dump())
    return LlmProviderOut.model_validate(data)


@router.put(
    "/providers/{provider_id}",
    response_model=LlmProviderOut,
    dependencies=[Depends(require_permission("model:manage"))],
)
async def update_provider(
    provider_id: int,
    payload: LlmProviderUpdate,
    session: SessionDep,
    _user: CurrentUser,
) -> LlmProviderOut:
    data = await LlmConfigService(session).update_provider(
        provider_id, payload.model_dump(exclude_unset=True)
    )
    return LlmProviderOut.model_validate(data)


@router.delete(
    "/providers/{provider_id}", dependencies=[Depends(require_permission("model:manage"))]
)
async def delete_provider(
    provider_id: int, session: SessionDep, _user: CurrentUser
) -> dict[str, bool]:
    await LlmConfigService(session).delete_provider(provider_id)
    return {"ok": True}


@router.post(
    "/providers/{provider_id}/toggle",
    response_model=LlmProviderOut,
    dependencies=[Depends(require_permission("model:manage"))],
)
async def toggle_provider(
    provider_id: int,
    payload: LlmProviderToggle,
    session: SessionDep,
    _user: CurrentUser,
) -> LlmProviderOut:
    data = await LlmConfigService(session).toggle_provider(
        provider_id,
        is_active=payload.is_active,
        relay_enabled=payload.relay_enabled,
    )
    return LlmProviderOut.model_validate(data)


@router.post(
    "/providers/{provider_id}/test",
    response_model=LlmProviderTestOut,
    dependencies=[Depends(require_permission("model:manage"))],
)
async def test_provider(
    provider_id: int,
    payload: LlmProviderTestRequest,
    session: SessionDep,
    _user: CurrentUser,
) -> LlmProviderTestOut:
    data = await LlmConfigService(session).test_provider(
        provider_id, payload.model_name
    )
    return LlmProviderTestOut.model_validate(data)


@router.post(
    "/providers/{provider_id}/debug-chat",
    dependencies=[Depends(require_permission("model:manage"))],
)
async def debug_chat_provider(
    provider_id: int,
    payload: LlmDebugChatRequest,
    session: SessionDep,
) -> StreamingResponse:
    row = await LlmConfigService(session).get_provider(provider_id)
    prepared = prepare_debug_chat(row, payload)

    async def event_stream():
        source = stream_debug_chat(prepared)
        async for item in with_heartbeat(source, settings.sse_heartbeat_seconds):
            if item is HEARTBEAT:
                yield HEARTBEAT_FRAME
                continue
            event, data = item
            yield _sse(event, data)

    return StreamingResponse(
        event_stream(), media_type="text/event-stream", headers=SSE_HEADERS
    )


@router.post("/providers/import-env", dependencies=[Depends(require_superuser)])
async def import_env_provider(session: SessionDep, _user: CurrentUser) -> dict:
    return await LlmConfigService(session).import_env_provider()


@router.get(
    "/model-price",
    response_model=LlmModelPriceOut,
    dependencies=[Depends(require_permission("model:view"))],
)
async def model_price(
    _user: CurrentUser,
    model_name: str = "",
    vendor: str = "",
    base_url: str = "",
) -> LlmModelPriceOut:
    resolved_vendor = vendor.strip() or model_prices.vendor_for_base_url(base_url)
    if model_prices.is_subscription_base_url(base_url):
        limits = model_prices.lookup(resolved_vendor, model_name) or {}
        return LlmModelPriceOut(
            found=False,
            subscription=True,
            vendor=resolved_vendor,
            model_name=model_name.strip(),
            context_window=int(limits.get("context_window") or 0),
        )
    hit = model_prices.lookup(resolved_vendor, model_name)
    if hit is None:
        return LlmModelPriceOut(
            found=False, vendor=resolved_vendor, model_name=model_name.strip()
        )
    return LlmModelPriceOut(found=True, **hit)


@router.post(
    "/model-prices/refresh", dependencies=[Depends(require_permission("model:manage"))]
)
async def refresh_model_prices(_user: CurrentUser) -> dict:
    return await model_prices.refresh()


@router.get(
    "/bindings",
    response_model=LlmBindingList,
    dependencies=[Depends(require_any_permission(*BINDING_READ))],
)
async def list_bindings(
    session: SessionDep,
    principal: CurrentPrincipal,
    call_point: str = "",
    scenario_id: str | None = None,
) -> LlmBindingList:
    if scenario_id:
        await ensure_scenario_in_scope(session, principal, scenario_id)
    items = await LlmConfigService(session).list_bindings(
        call_point=call_point, scenario_id=scenario_id
    )
    if principal.agent_scope is not None:
        visible = await _visible_scenario_ids(session, principal.agent_scope)
        items = [
            item
            for item in items
            if not item.get("scenario_id") or item["scenario_id"] in visible
        ]
    return LlmBindingList(
        items=[LlmBindingOut.model_validate(item) for item in items], total=len(items)
    )


@router.post("/bindings", response_model=LlmBindingOut)
async def create_binding(
    payload: LlmBindingCreate, session: SessionDep, principal: CurrentPrincipal
) -> LlmBindingOut:
    await _ensure_binding_write(
        session, principal, payload.call_point, payload.scenario_id
    )
    data = await LlmConfigService(session).create_binding(payload.model_dump())
    return LlmBindingOut.model_validate(data)


@router.put("/bindings/{binding_id}", response_model=LlmBindingOut)
async def update_binding(
    binding_id: int,
    payload: LlmBindingUpdate,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> LlmBindingOut:
    service = LlmConfigService(session)
    existing = await service.get_binding(binding_id)
    effective_call_point = (
        payload.call_point if payload.call_point is not None else existing.call_point
    )
    effective_scenario_id = (
        payload.scenario_id
        if payload.scenario_id is not None
        else existing.scenario_id
    )
    await _ensure_binding_write(
        session, principal, existing.call_point, existing.scenario_id
    )
    await _ensure_binding_write(
        session, principal, effective_call_point, effective_scenario_id
    )
    data = await service.update_binding(
        binding_id, payload.model_dump(exclude_unset=True)
    )
    return LlmBindingOut.model_validate(data)


@router.delete("/bindings/{binding_id}")
async def delete_binding(
    binding_id: int, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, bool]:
    service = LlmConfigService(session)
    existing = await service.get_binding(binding_id)
    await _ensure_binding_write(
        session, principal, existing.call_point, existing.scenario_id
    )
    await service.delete_binding(binding_id)
    return {"ok": True}


@router.get(
    "/routing", dependencies=[Depends(require_any_permission(*ROUTING_READ))]
)
async def routing(session: SessionDep, principal: CurrentPrincipal, scenario_id: str = "") -> dict:
    if scenario_id:
        await ensure_scenario_in_scope(session, principal, scenario_id)
    data = await LlmConfigService(session).describe_routing(scenario_id=scenario_id)
    if principal.agent_scope is not None:
        visible = await _visible_scenario_ids(session, principal.agent_scope)
        data["bindings"] = [
            item
            for item in data.get("bindings", [])
            if not item.get("scenario_id") or item["scenario_id"] in visible
        ]
    return data


@router.post(
    "/refresh", dependencies=[Depends(require_permission("model:assign"))]
)
async def refresh_registry(session: SessionDep, _user: CurrentUser) -> dict:
    ok = await llm_registry.refresh()
    tests = await LlmConfigService(session).test_all_providers()
    failed = [item for item in tests if not item["ok"]]
    return {
        "ok": ok and not failed,
        "snapshot": {
            "loaded": llm_registry.snapshot_loaded(),
            "age_seconds": int(llm_registry.snapshot_age_seconds()),
        },
        "tests": {
            "total": len(tests),
            "passed": len(tests) - len(failed),
            "failed": len(failed),
            "results": tests,
        },
    }
