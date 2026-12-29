from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import SessionDep, require_superuser
from app.core.errors import ServiceError
from app.services import usage_stats

PIPELINE = "model_proxy"
CALL_POINT_PREFIX = "relay_"
BREAKDOWN_DIMENSIONS = ("model", "api_key")

router = APIRouter(
    prefix="/relay",
    tags=["model-proxy"],
    dependencies=[Depends(require_superuser)],
)


@router.get("/usage/summary")
async def relay_summary(
    session: SessionDep,
    start: str = "",
    end: str = "",
    provider_key: str = "",
    api_key_id: str = "",
) -> dict[str, Any]:
    rng = usage_stats.parse_range(start, end)
    return await usage_stats.summary(
        session,
        rng,
        pipeline=PIPELINE,
        call_point_prefix=CALL_POINT_PREFIX,
        include_relay=True,
        budget_kind="relay",
        api_key_id=api_key_id,
        provider_key=provider_key,
    )


@router.get("/usage/timeseries")
async def relay_timeseries(
    session: SessionDep,
    start: str = "",
    end: str = "",
    granularity: str = "day",
    provider_key: str = "",
    api_key_id: str = "",
) -> dict[str, Any]:
    rng = usage_stats.parse_range(start, end)
    items = await usage_stats.timeseries(
        session,
        rng,
        granularity,
        pipeline=PIPELINE,
        call_point_prefix=CALL_POINT_PREFIX,
        include_relay=True,
        api_key_id=api_key_id,
        provider_key=provider_key,
    )
    return {"granularity": granularity, "items": items}


@router.get("/usage/breakdown")
async def relay_breakdown(
    session: SessionDep,
    start: str = "",
    end: str = "",
    dimension: str = "model",
    limit: int = 20,
    provider_key: str = "",
    api_key_id: str = "",
) -> dict[str, Any]:
    if dimension not in BREAKDOWN_DIMENSIONS:
        raise ServiceError("dimension must be model or api_key", 400)
    rng = usage_stats.parse_range(start, end)
    items = await usage_stats.breakdown(
        session,
        rng,
        dimension,
        limit=limit,
        call_point_prefix=CALL_POINT_PREFIX,
        include_relay=True,
        api_key_id=api_key_id,
        provider_key=provider_key,
    )
    return {"dimension": dimension, "items": items}


@router.get("/usage/requests")
async def relay_requests(
    session: SessionDep,
    start: str = "",
    end: str = "",
    offset: int = 0,
    limit: int = 20,
    provider_key: str = "",
    api_key_id: str = "",
) -> dict[str, Any]:
    rng = usage_stats.parse_range(start, end)
    items, total = await usage_stats.list_requests(
        session,
        rng,
        offset=offset,
        limit=limit,
        pipeline=PIPELINE,
        include_relay=True,
        api_key_id=api_key_id,
        provider_key=provider_key,
    )
    return {"items": items, "total": total}