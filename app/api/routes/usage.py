from typing import Any

from fastapi import APIRouter, Body, Depends

from app.api.deps import (
    CurrentPrincipal,
    SessionDep,
    ensure_session_in_scope,
    require_permission,
    require_superuser,
)
from app.core.config import settings
from app.core.errors import ServiceError
from app.core.scoping import ensure_agent_in_scope
from app.services import usage_alerts, usage_stats, vendor_balance

router = APIRouter(
    prefix="/usage",
    tags=["usage"],
    dependencies=[Depends(require_permission("usage:view"))],
)


def _check_agent(principal: CurrentPrincipal, agent_id: str) -> None:
    if agent_id.strip():
        ensure_agent_in_scope(principal.agent_scope, agent_id.strip())


def _ensure_api_key_scope(
    principal: CurrentPrincipal, *, dimension: str = "", api_key_id: str = ""
) -> None:
    if (dimension == "api_key" or api_key_id) and principal.agent_scope is not None:
        raise ServiceError("仅超级管理员可查看 API Key 维度", 403)


@router.get("/deepseek/overview")
async def deepseek_overview(
    session: SessionDep,
    principal: CurrentPrincipal,
    start: str = "",
    end: str = "",
    dimension: str = "agent",
) -> dict[str, Any]:
    rng = usage_stats.parse_range(start, end)
    if principal.agent_scope is not None:
        return {
            "enabled": True,
            "available": False,
            "currency": settings.usage_currency,
            "timezone": settings.usage_timezone,
            "range": {"start": rng.start.isoformat(), "end": rng.end.isoformat()},
            "accounts": [],
            "errors": [],
            "reconciliation": {
                "totals": {
                    "official": 0,
                    "local": 0,
                    "diff": 0,
                    "ratio": None,
                    "status": "insufficient",
                    "coverage": 0,
                    "factor": None,
                    "topup": 0,
                },
                "items": [],
                "attribution": [],
            },
            "notes": ["仅超级管理员可查看 DeepSeek 账户余额"],
        }
    try:
        return await vendor_balance.overview(
            session, rng.start, rng.end, dimension=dimension
        )
    except ValueError as exc:
        raise ServiceError(str(exc), 400) from exc


@router.post(
    "/deepseek/sync", dependencies=[Depends(require_superuser)]
)
async def deepseek_sync(
    session: SessionDep,
    start: str = "",
    end: str = "",
    dimension: str = "agent",
) -> dict[str, Any]:
    rng = usage_stats.parse_range(start, end)
    await vendor_balance.sync_once(session, ignore_backoff=True)
    try:
        return await vendor_balance.overview(
            session, rng.start, rng.end, dimension=dimension
        )
    except ValueError as exc:
        raise ServiceError(str(exc), 400) from exc


@router.get("/summary")
async def summary(
    session: SessionDep,
    principal: CurrentPrincipal,
    start: str = "",
    end: str = "",
    agent_id: str = "",
    scenario_id: str = "",
    api_key_id: str = "",
) -> dict[str, Any]:
    _check_agent(principal, agent_id)
    _ensure_api_key_scope(principal, api_key_id=api_key_id)
    rng = usage_stats.parse_range(start, end)
    return await usage_stats.summary(
        session,
        rng,
        agent_id=agent_id,
        scenario_id=scenario_id,
        agent_ids=principal.agent_scope,
        api_key_id=api_key_id,
        budget_kind="agent",
    )


@router.get("/timeseries")
async def timeseries(
    session: SessionDep,
    principal: CurrentPrincipal,
    start: str = "",
    end: str = "",
    granularity: str = "day",
    agent_id: str = "",
    scenario_id: str = "",
    api_key_id: str = "",
) -> dict[str, Any]:
    _check_agent(principal, agent_id)
    _ensure_api_key_scope(principal, api_key_id=api_key_id)
    rng = usage_stats.parse_range(start, end)
    items = await usage_stats.timeseries(
        session,
        rng,
        granularity,
        agent_id=agent_id,
        scenario_id=scenario_id,
        agent_ids=principal.agent_scope,
        api_key_id=api_key_id,
    )
    return {"granularity": granularity, "items": items}


@router.get("/breakdown")
async def breakdown(
    session: SessionDep,
    principal: CurrentPrincipal,
    start: str = "",
    end: str = "",
    dimension: str = "agent",
    limit: int = 20,
    agent_id: str = "",
    scenario_id: str = "",
    api_key_id: str = "",
) -> dict[str, Any]:
    _check_agent(principal, agent_id)
    _ensure_api_key_scope(principal, dimension=dimension, api_key_id=api_key_id)
    rng = usage_stats.parse_range(start, end)
    items = await usage_stats.breakdown(
        session,
        rng,
        dimension,
        limit=limit,
        agent_id=agent_id,
        scenario_id=scenario_id,
        agent_ids=principal.agent_scope,
        api_key_id=api_key_id,
    )
    return {"dimension": dimension, "items": items}


@router.get("/requests")
async def requests_list(
    session: SessionDep,
    principal: CurrentPrincipal,
    start: str = "",
    end: str = "",
    agent_id: str = "",
    scenario_id: str = "",
    session_id: str = "",
    offset: int = 0,
    limit: int = 20,
    api_key_id: str = "",
) -> dict[str, Any]:
    _check_agent(principal, agent_id)
    _ensure_api_key_scope(principal, api_key_id=api_key_id)
    rng = usage_stats.parse_range(start, end)
    items, total = await usage_stats.list_requests(
        session,
        rng,
        agent_id=agent_id,
        scenario_id=scenario_id,
        session_id=session_id,
        offset=offset,
        limit=limit,
        agent_ids=principal.agent_scope,
        api_key_id=api_key_id,
    )
    return {"items": items, "total": total}


@router.get("/requests/{request_id}")
async def request_detail(
    request_id: str, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, Any]:
    data = await usage_stats.get_request(session, request_id)
    ensure_agent_in_scope(
        principal.agent_scope, str(data["request"].get("agent_id") or "")
    )
    return data


@router.get("/sessions/{session_id}")
async def session_usage(
    session_id: str, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, Any]:
    await ensure_session_in_scope(session, principal, session_id)
    items = await usage_stats.session_usage(session, session_id)
    return {"items": items}


@router.get("/api-keys/status", dependencies=[Depends(require_superuser)])
async def api_key_status(session: SessionDep) -> dict[str, Any]:
    return {"items": await usage_stats.api_key_daily_status(session)}


@router.get("/budgets")
async def budgets(
    session: SessionDep, principal: CurrentPrincipal, kind: str = "agent"
) -> dict[str, Any]:
    return {
        "items": await usage_alerts.list_budgets(
            session, principal.agent_scope, kind=kind
        )
    }


@router.post(
    "/budgets", dependencies=[Depends(require_permission("usage:manage"))]
)
async def create_budget(
    session: SessionDep,
    principal: CurrentPrincipal,
    payload: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    return await usage_alerts.create_budget(
        session, payload, principal.agent_scope
    )


@router.put(
    "/budgets/{budget_id}",
    dependencies=[Depends(require_permission("usage:manage"))],
)
async def update_budget(
    budget_id: int,
    session: SessionDep,
    principal: CurrentPrincipal,
    payload: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    return await usage_alerts.update_budget(
        session, budget_id, payload, principal.agent_scope
    )


@router.delete(
    "/budgets/{budget_id}",
    dependencies=[Depends(require_permission("usage:manage"))],
)
async def delete_budget(
    budget_id: int, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, bool]:
    await usage_alerts.delete_budget(session, budget_id, principal.agent_scope)
    return {"ok": True}


@router.get("/budgets/status")
async def budget_status(
    session: SessionDep, principal: CurrentPrincipal, kind: str = "agent"
) -> dict[str, Any]:
    return {
        "items": await usage_stats.budget_status(
            session, agent_scope=principal.agent_scope, kind=kind
        )
    }


@router.post(
    "/budgets/{budget_id}/test-email",
    dependencies=[Depends(require_permission("usage:manage"))],
)
async def test_email(
    budget_id: int, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, bool]:
    return await usage_alerts.test_email(
        session, budget_id, principal.agent_scope, triggered_by=principal.user.username
    )