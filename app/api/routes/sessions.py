from fastapi import APIRouter, Depends
from sqlalchemy import select

from app.api.deps import (
    CurrentPrincipal,
    SessionDep,
    ensure_session_in_scope,
    require_any_permission,
    require_permission,
)
from app.core import langfuse
from app.core.errors import ServiceError
from app.models.agent import Agent, AgentScenario
from app.models.session import PipelineRun
from app.schemas import (
    MessageOut,
    PipelineRunOut,
    SessionBindUserRequest,
    SessionDetail,
    SessionList,
    SessionOut,
    SessionTurnsOut,
    TraceObservationOut,
    TraceSummaryOut,
    TurnTraceOut,
)
from app.services import session_turns, usage_stats
from app.services import vault as vault_service
from app.services.attachments import sign_message_out
from app.services.chat_trace import overlay_route_trace
from app.services.end_users import EndUserService
from app.services.session_state import parse_state
from app.services.sessions import SessionRepository

router = APIRouter(prefix="/sessions", tags=["sessions"])


async def _session_out(
    session,
    chat_session,
    repo: SessionRepository,
    running: dict[str, str] | None = None,
) -> SessionOut:
    agent = await session.get(Agent, chat_session.agent_id)
    scenario = (
        await session.get(AgentScenario, chat_session.scenario_id)
        if chat_session.scenario_id
        else None
    )
    count = await repo.message_count(chat_session.id)
    running_run_id = (
        running.get(chat_session.id)
        if running is not None
        else await repo.running_run_public_id(chat_session.id)
    )
    state = parse_state(chat_session.state_json) if chat_session.state_json else None
    goal = (state or {}).get("goal") or {}
    enterprise_name = ""
    if chat_session.enterprise_id:
        from app.models.end_user import Enterprise

        enterprise = await session.get(Enterprise, chat_session.enterprise_id)
        if enterprise is not None:
            enterprise_name = enterprise.name
    return SessionOut.model_validate(chat_session).model_copy(
        update={
            "message_count": count,
            "agent_name": agent.name if agent else "",
            "scenario_name": scenario.name if scenario else "",
            "running_run_id": running_run_id,
            "state_goal": str(goal.get("text") or ""),
            "state_status": str(goal.get("status") or ""),
            "enterprise_id": chat_session.enterprise_id or "",
            "enterprise_name": enterprise_name,
        }
    )


@router.get(
    "",
    response_model=SessionList,
    dependencies=[Depends(require_any_permission("session:view", "chat:debug"))],
)
async def list_sessions(
    session: SessionDep,
    principal: CurrentPrincipal,
    agent_id: str = "",
    scenario_id: str = "",
    user_id: str = "",
    session_id: str = "",
    offset: int = 0,
    limit: int = 20,
) -> SessionList:
    repo = SessionRepository(session)
    rows, total = await repo.list(
        agent_id=agent_id,
        scenario_id=scenario_id,
        user_id=user_id,
        session_id=session_id,
        offset=offset,
        limit=limit,
        agent_ids=principal.agent_scope,
    )
    running = await repo.list_running_run_ids([row.id for row in rows])
    items = [await _session_out(session, row, repo, running) for row in rows]
    return SessionList(items=items, total=total)


@router.get(
    "/{session_id}",
    response_model=SessionDetail,
    dependencies=[Depends(require_any_permission("session:view", "chat:debug"))],
)
async def get_session_detail(
    session_id: str, session: SessionDep, principal: CurrentPrincipal
) -> SessionDetail:
    repo = SessionRepository(session)
    chat_session = await ensure_session_in_scope(session, principal, session_id)
    messages = await repo.list_messages(session_id)
    runs = await repo.list_runs(session_id)
    usage_items = await usage_stats.session_usage(session, session_id)
    usage_map = {item["message_id"]: item for item in usage_items}
    messages_out = []
    from app.services.field_crypto import decrypt_text
    from app.services.message_outbox import MessageOutboxService

    for item in messages:
        message = MessageOut.model_validate(item)
        if item.content_type == "json":
            message = message.model_copy(update={"content": decrypt_text(item.content)})
        usage = usage_map.get(item.id)
        if usage is not None:
            message = message.model_copy(update={"usage": usage})
        origin = ""
        trace = item.trace if isinstance(item.trace, dict) else {}
        if trace.get("action") == "human_reply" or trace.get("source") == "handoff":
            origin = "human"
        messages_out.append(
            sign_message_out(message.model_copy(update={"origin": origin}))
        )

    pending = await MessageOutboxService(session).list_pending(
        chat_session.id, after=0, limit=100
    )
    for row in pending:
        synthetic = MessageOut(
            id=-row.id,
            session_id=row.session_id,
            role="assistant",
            content=row.content,
            content_type=row.content_type or "text",
            tool_name="",
            trace={
                "action": "human_reply",
                "source": "handoff",
                "case_id": row.handoff_case_public_id,
                "operator": row.operator_name,
                "pending": True,
            },
            attachments=[],
            created_at=row.created_at,
            origin="pending",
        )
        messages_out.append(synthetic)

    messages_out.sort(key=lambda item: item.created_at)
    return SessionDetail(
        session=await _session_out(session, chat_session, repo),
        messages=messages_out,
        runs=[PipelineRunOut.model_validate(item) for item in runs],
        state=parse_state(chat_session.state_json) if chat_session.state_json else None,
    )


@router.delete(
    "/{session_id}", dependencies=[Depends(require_permission("session:manage"))]
)
async def delete_session(
    session_id: str, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, bool]:
    await ensure_session_in_scope(session, principal, session_id)
    await SessionRepository(session).delete(session_id)
    await session.commit()
    return {"ok": True}


@router.put(
    "/{session_id}/user",
    response_model=SessionOut,
    dependencies=[Depends(require_permission("session:manage"))],
)
async def bind_session_user(
    session_id: str,
    payload: SessionBindUserRequest,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> SessionOut:
    repo = SessionRepository(session)
    chat_session = await ensure_session_in_scope(session, principal, session_id)
    end_user_service = EndUserService(session)
    end_user = await end_user_service.get(payload.user_id)
    if chat_session.user_id and chat_session.user_id != end_user.id:
        raise ServiceError("会话与用户不匹配", 409)
    chat_session.user_id = end_user.id
    await end_user_service.record_agent_usage(end_user.id, chat_session.agent_id)
    await session.commit()
    return await _session_out(session, chat_session, repo)


@router.get(
    "/{session_id}/runs",
    response_model=list[PipelineRunOut],
    dependencies=[Depends(require_any_permission("session:view", "chat:debug"))],
)
async def list_runs(
    session_id: str, session: SessionDep, principal: CurrentPrincipal
) -> list[PipelineRunOut]:
    await ensure_session_in_scope(session, principal, session_id)
    runs = await SessionRepository(session).list_runs(session_id)
    return [PipelineRunOut.model_validate(item) for item in runs]


@router.get(
    "/{session_id}/turns",
    response_model=SessionTurnsOut,
    dependencies=[Depends(require_any_permission("session:view", "chat:debug"))],
)
async def get_session_turns(
    session_id: str,
    session: SessionDep,
    principal: CurrentPrincipal,
    limit: int = session_turns.DEFAULT_TURN_LIMIT,
    before: int | None = None,
    with_messages: bool = True,
) -> SessionTurnsOut:
    repo = SessionRepository(session)
    chat_session = await ensure_session_in_scope(session, principal, session_id)
    turns, total, has_more = await session_turns.list_turns(
        session,
        chat_session,
        limit=limit,
        before=before,
        with_messages=with_messages,
    )
    contents = [
        message.content for turn in turns for message in turn.get("messages") or []
    ]
    if contents:
        rendered = await vault_service.render_texts_for_admin(
            session, contents, plaintext=principal.is_superuser
        )
        cursor = 0
        for turn in turns:
            for message in turn.get("messages") or []:
                message.content = rendered[cursor]
                cursor += 1
    return SessionTurnsOut(
        session=await _session_out(session, chat_session, repo),
        turns=turns,
        state=parse_state(chat_session.state_json) if chat_session.state_json else None,
        total=total,
        has_more=has_more,
    )


@router.get(
    "/{session_id}/turns/{turn_index}/trace",
    response_model=TurnTraceOut,
    dependencies=[Depends(require_any_permission("session:view", "chat:debug"))],
)
async def get_turn_trace(
    session_id: str,
    turn_index: int,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> TurnTraceOut:
    chat_session = await ensure_session_in_scope(session, principal, session_id)
    turn = await session_turns.get_turn(session, chat_session, turn_index)
    if turn is None:
        raise ServiceError("轮次不存在", 404)
    if not turn["trace_id"]:
        raise ServiceError("该轮次发生在接入 Langfuse 之前，无 trace 数据", 409)

    client = langfuse.get_client()
    if client is None:
        raise ServiceError("未配置 Langfuse：请设置 OH_LANGFUSE_ENABLED 与密钥", 503)
    try:
        data = await client.read_trace(turn["trace_id"])
    except langfuse.LangfuseNotConfigured as exc:
        raise ServiceError(str(exc), 503) from exc
    except langfuse.LangfuseNotFound as exc:
        raise ServiceError(str(exc), 404) from exc
    except langfuse.LangfuseError as exc:
        raise ServiceError(str(exc), 502) from exc

    raw_observations = list(data.get("observations") or [])
    route_trace = (
        await session.execute(
            select(PipelineRun.route_trace).where(PipelineRun.trace_id == turn["trace_id"])
        )
    ).scalar_one_or_none()
    overlay_route_trace(raw_observations, route_trace if isinstance(route_trace, list) else [])
    observations = [TraceObservationOut.model_validate(item) for item in raw_observations]
    return TurnTraceOut(
        turn_index=turn_index,
        trace_id=turn["trace_id"],
        name=str(data.get("name") or "chat_request"),
        session_id=str(data.get("session_id") or ""),
        user_id=str(data.get("user_id") or ""),
        timestamp=data.get("timestamp"),
        latency_ms=int(data.get("latency_ms") or 0),
        total_cost=float(data.get("total_cost") or 0),
        input=data.get("input"),
        output=data.get("output"),
        metadata=data.get("metadata") or {},
        summary=_trace_summary(turn, observations, data),
        observations=observations,
    )


def _trace_summary(turn: dict[str, object], observations, data: dict) -> TraceSummaryOut:
    input_tokens = output_tokens = total_tokens = 0
    tool_calls = llm_calls = 0
    for item in observations:
        if item.type == "generation":
            llm_calls += 1
        if item.name.startswith("tool:") or "tool" in item.metadata:
            tool_calls += 1
        usage = item.usage or {}
        input_tokens += int(usage.get("input") or 0)
        output_tokens += int(usage.get("output") or 0)
        total_tokens += int(usage.get("total") or 0)
    latency = int(data.get("latency_ms") or 0) or int(turn.get("duration_ms") or 0)
    return TraceSummaryOut(
        status=str(turn.get("status") or "reply"),
        duration_ms=latency,
        node_count=len(observations),
        tool_calls=tool_calls,
        llm_calls=llm_calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        total_cost=float(data.get("total_cost") or 0),
    )