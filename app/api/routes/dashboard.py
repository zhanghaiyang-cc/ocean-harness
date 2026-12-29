from datetime import date

from fastapi import APIRouter, Depends
from sqlalchemy import func, select

from app.api.deps import CurrentPrincipal, SessionDep, require_permission
from app.api.routes.sessions import _session_out
from app.core.scoping import scope_filter
from app.mcp.models import CAPABILITY_TYPE_MCP_TOOL
from app.mcp.registry import MCP_TOOLS
from app.models.agent import Agent, AgentScenario
from app.models.session import ChatSession, Message, PipelineRun
from app.models.app import App
from app.services import usage_stats
from app.services.sessions import SessionRepository

router = APIRouter(
    prefix="/dashboard",
    tags=["dashboard"],
    dependencies=[Depends(require_permission("dashboard:view"))],
)


async def _count(session, model, *conditions) -> int:
    stmt = select(func.count()).select_from(model)
    if conditions:
        stmt = stmt.where(*conditions)
    return int((await session.execute(stmt)).scalar_one())


async def _count_child(session, model, agent_ids: frozenset[str] | None) -> int:
    if agent_ids is None:
        return await _count(session, model)
    session_ids = select(ChatSession.id).where(
        *scope_filter(ChatSession.agent_id, agent_ids)
    )
    return await _count(session, model, model.session_id.in_(session_ids))


@router.get("/summary")
async def summary(session: SessionDep, principal: CurrentPrincipal) -> dict:
    scope = principal.agent_scope
    can_agent = principal.can("agent:view")
    can_session = principal.can("session:view")
    can_usage = principal.can("usage:view")
    can_app = principal.can("app:view")
    can_mcp = principal.can("mcp:view")
    can_plugin = principal.can("plugin:view")

    agent_count = (
        await _count(session, Agent, *scope_filter(Agent.id, scope))
        if can_agent
        else 0
    )
    scenario_count = (
        await _count(
            session, AgentScenario, *scope_filter(AgentScenario.agent_id, scope)
        )
        if can_agent
        else 0
    )
    session_count = (
        await _count(session, ChatSession, *scope_filter(ChatSession.agent_id, scope))
        if can_session
        else 0
    )
    message_count = (
        await _count_child(session, Message, scope) if can_session else 0
    )
    pipeline_run_count = (
        await _count_child(session, PipelineRun, scope) if can_session else 0
    )

    today_tokens = month_tokens = 0
    month_amount = 0.0
    budget_alerts = 0
    if can_usage:
        today = usage_stats.local_today()
        today_summary = await usage_stats.summary(
            session,
            usage_stats.UsageRange(today, today),
            agent_ids=scope,
        )
        month_start = date(today.year, today.month, 1)
        month_summary = await usage_stats.summary(
            session,
            usage_stats.UsageRange(month_start, today),
            agent_ids=scope,
        )
        budget_items = await usage_stats.budget_status(session, agent_scope=scope)
        today_tokens = today_summary["totals"]["total_tokens"]
        month_tokens = month_summary["totals"]["total_tokens"]
        month_amount = month_summary["totals"]["amount"]
        budget_alerts = len(
            [item for item in budget_items if item["threshold_reached"]]
        )

    repo = SessionRepository(session)
    recent: list = []
    if can_session:
        recent, _total = await repo.list(limit=6, agent_ids=scope)

    return {
        "agents": agent_count,
        "scenarios": scenario_count,
        "apps": await _count(session, App) if can_app else 0,
        "tools": len(
            [
                tool
                for tool in MCP_TOOLS.tools
                if tool.capability_type == CAPABILITY_TYPE_MCP_TOOL
            ]
        )
        if can_mcp
        else 0,
        "plugins": len([tool for tool in MCP_TOOLS.tools if tool.plugin_type])
        if can_plugin
        else 0,
        "sessions": session_count,
        "messages": message_count,
        "pipeline_runs": pipeline_run_count,
        "today_tokens": today_tokens,
        "month_tokens": month_tokens,
        "month_amount": month_amount,
        "budget_alerts": budget_alerts,
        "recent_sessions": [
            (await _session_out(session, row, repo)).model_dump(mode="json")
            for row in recent
        ],
    }