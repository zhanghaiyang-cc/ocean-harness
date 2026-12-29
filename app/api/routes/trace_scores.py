from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentPrincipal, SessionDep, require_permission
from app.core.errors import ServiceError
from app.core.scoping import ensure_agent_in_scope
from app.core.timeutils import local_day_bounds
from app.models.agent import Agent, AgentScenario
from app.models.trace_score import TraceScore
from app.schemas import TraceScoreList, TraceScoreOut, TraceScoreSummary
from app.services.usage_stats import UsageRange, parse_range

router = APIRouter(
    prefix="/trace-scores",
    tags=["trace-scores"],
    dependencies=[Depends(require_permission("trace:view"))],
)

TOP_FAILURE_LIMIT = 5


def _validate_scores(min_score: int | None, max_score: int | None) -> None:
    for name, value in (("min_score", min_score), ("max_score", max_score)):
        if value is not None and not 0 <= value <= 100:
            raise ServiceError(f"invalid query: {name} must be between 0 and 100", 400)
    if min_score is not None and max_score is not None and min_score > max_score:
        raise ServiceError(
            "invalid query: min_score must not be greater than max_score", 400
        )


def _filters(
    rng: UsageRange,
    principal: CurrentPrincipal,
    *,
    agent_id: str = "",
    scenario_id: str = "",
    session_id: str = "",
    status: str = "",
    keyword: str = "",
    min_score: int | None = None,
    max_score: int | None = None,
) -> list[Any]:
    lower, upper = local_day_bounds(rng.start, rng.end, rng.tz)
    filters: list[Any] = [
        TraceScore.created_at >= lower,
        TraceScore.created_at < upper,
    ]
    if principal.agent_scope is not None:
        if not principal.agent_scope:
            raise ServiceError("无权访问该 Agent", 403)
        filters.append(TraceScore.agent_id.in_(list(principal.agent_scope)))
    if agent_id:
        ensure_agent_in_scope(principal.agent_scope, agent_id)
        filters.append(TraceScore.agent_id == agent_id)
    if scenario_id:
        filters.append(TraceScore.scenario_id == scenario_id)
    if session_id:
        filters.append(TraceScore.session_id == session_id)
    if status:
        filters.append(TraceScore.status == status)
    if min_score is not None:
        filters.append(TraceScore.score >= min_score)
    if max_score is not None:
        filters.append(TraceScore.score <= max_score)
    if keyword.strip():
        pattern = f"%{keyword.strip()}%"
        filters.append(
            or_(
                TraceScore.trace_id.like(pattern),
                TraceScore.request_id.like(pattern),
                TraceScore.entry_summary.like(pattern),
            )
        )
    return filters


async def _names(session: AsyncSession, model: Any, ids: set[str]) -> dict[str, str]:
    if not ids:
        return {}
    rows = (
        await session.execute(select(model.id, model.name).where(model.id.in_(ids)))
    ).all()
    return {str(row[0]): str(row[1]) for row in rows}


async def _out(session: AsyncSession, row: TraceScore) -> TraceScoreOut:
    agent_names = await _names(session, Agent, {row.agent_id} if row.agent_id else set())
    scenario_names = await _names(
        session, AgentScenario, {row.scenario_id} if row.scenario_id else set()
    )
    return TraceScoreOut.model_validate(row).model_copy(
        update={
            "agent_name": agent_names.get(row.agent_id, ""),
            "scenario_name": scenario_names.get(row.scenario_id, ""),
        }
    )


@router.get("", response_model=TraceScoreList)
async def list_scores(
    session: SessionDep,
    principal: CurrentPrincipal,
    status: str = "",
    agent_id: str = "",
    scenario_id: str = "",
    session_id: str = "",
    min_score: int | None = None,
    max_score: int | None = None,
    start: str = "",
    end: str = "",
    keyword: str = "",
    offset: int = 0,
    limit: int = 20,
) -> TraceScoreList:
    if offset < 0:
        raise ServiceError("invalid query: offset must not be negative", 400)
    if limit < 1 or limit > 100:
        raise ServiceError("invalid query: limit must be between 1 and 100", 400)
    _validate_scores(min_score, max_score)
    rng = parse_range(start, end)
    filters = _filters(
        rng,
        principal,
        agent_id=agent_id,
        scenario_id=scenario_id,
        session_id=session_id,
        status=status,
        keyword=keyword,
        min_score=min_score,
        max_score=max_score,
    )

    total = int(
        (
            await session.execute(select(func.count()).select_from(TraceScore).where(*filters))
        ).scalar_one()
    )
    rows = (
        await session.execute(
            select(TraceScore)
            .where(*filters)
            .order_by(TraceScore.created_at.desc(), TraceScore.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()

    agent_names = await _names(session, Agent, {row.agent_id for row in rows if row.agent_id})
    scenario_names = await _names(
        session, AgentScenario, {row.scenario_id for row in rows if row.scenario_id}
    )
    items = [
        TraceScoreOut.model_validate(row).model_copy(
            update={
                "agent_name": agent_names.get(row.agent_id, ""),
                "scenario_name": scenario_names.get(row.scenario_id, ""),
            }
        )
        for row in rows
    ]
    return TraceScoreList(items=items, total=total)


@router.get("/summary", response_model=TraceScoreSummary)
async def get_summary(
    session: SessionDep,
    principal: CurrentPrincipal,
    start: str = "",
    end: str = "",
    agent_id: str = "",
    scenario_id: str = "",
) -> TraceScoreSummary:
    rng = parse_range(start, end)
    filters = _filters(
        rng, principal, agent_id=agent_id, scenario_id=scenario_id
    )

    total = int(
        (
            await session.execute(select(func.count()).select_from(TraceScore).where(*filters))
        ).scalar_one()
    )
    avg_score = float(
        (
            await session.execute(select(func.avg(TraceScore.score)).where(*filters))
        ).scalar_one()
        or 0.0
    )
    status_rows = (
        await session.execute(
            select(TraceScore.status, func.count()).where(*filters).group_by(TraceScore.status)
        )
    ).all()
    reason_rows = (
        await session.execute(
            select(TraceScore.entry_summary, func.count())
            .where(*filters, TraceScore.entry_summary != "")
            .group_by(TraceScore.entry_summary)
            .order_by(func.count().desc())
            .limit(TOP_FAILURE_LIMIT)
        )
    ).all()
    return TraceScoreSummary(
        total=total,
        avg_score=round(avg_score, 2),
        by_status={str(row[0]): int(row[1]) for row in status_rows},
        top_entry_reasons=[
            {"reason": str(row[0]), "count": int(row[1])} for row in reason_rows
        ],
    )


@router.get("/{score_id}", response_model=TraceScoreOut)
async def get_score(
    score_id: int, session: SessionDep, principal: CurrentPrincipal
) -> TraceScoreOut:
    row = await session.get(TraceScore, score_id)
    if row is None:
        raise ServiceError("trace score not found", 404)
    ensure_agent_in_scope(principal.agent_scope, row.agent_id)
    return await _out(session, row)