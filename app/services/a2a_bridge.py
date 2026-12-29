"""Server-side A2A bridge: AgentCard, handler cache, executor and task store."""

from __future__ import annotations

from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.database import SessionLocal
from app.mcp.a2a_tools import A2aToolRow
from app.mcp.agent_scenario_tools import (
    _chat_service_cls,
    _final_reply,
    _safe_snapshot,
    _session_usable,
)
from app.models.a2a_task import A2aTask
from app.models.agent import Agent, AgentScenario
from app.models.base import new_id, utcnow
from app.models.session import ChatSession
from app.services import chat_runs
from app.services.a2a_expose import REASONING_LEVELS, normalize_a2a_expose_config


async def load_exposed_row_by_slug(agent_slug: str) -> A2aToolRow | None:
    slug = (agent_slug or "").strip()
    if not slug:
        return None
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(AgentScenario, Agent)
                .join(Agent, Agent.id == AgentScenario.agent_id)
                .where(AgentScenario.is_active.is_(True))
            )
        ).all()
    for scenario, agent in rows:
        cfg = normalize_a2a_expose_config(scenario.extra, strict=False)
        if not cfg["enabled"] or cfg["agent_slug"] != slug:
            continue
        return A2aToolRow(
            id=scenario.id,
            agent_id=scenario.agent_id,
            agent_name=agent.name,
            scenario_name=scenario.name,
            title=cfg["title"] or scenario.name,
            description=cfg["description"] or scenario.description,
            agent_slug=slug,
            tool_id=f"a2a_{slug}",
        )
    return None


def build_agent_card(row: A2aToolRow, base_url: str):
    from a2a.types import (
        AgentCapabilities,
        AgentCard,
        AgentInterface,
        AgentSkill,
        APIKeySecurityScheme,
        SecurityScheme,
    )

    slug = row.agent_slug
    return AgentCard(
        name=row.title,
        description=row.description,
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(id=slug, name=row.title, description=row.description, tags=["agent"])
        ],
        supported_interfaces=[
            AgentInterface(
                url=f"{base_url.rstrip('/')}/v1/a2a/{slug}",
                protocol_binding="JSONRPC",
                protocol_version="0.3",
            )
        ],
        security_schemes={
            "apiKey": SecurityScheme(
                api_key_security_scheme=APIKeySecurityScheme(
                    location="header", name="Authorization"
                )
            )
        },
    )


_handlers: dict[tuple[str, str, str, bool], Any] = {}


def invalidate(slug: str | None = None) -> None:
    if slug is None:
        _handlers.clear()
        return
    for key in [k for k in _handlers if k[0] == slug]:
        _handlers.pop(key, None)


async def get_handler(row: A2aToolRow, key: Any, end_user: Any, base_url: str):
    from a2a.server.request_handlers import DefaultRequestHandler

    cache_key = (row.agent_slug, key.id, end_user.id, bool(key.can_control_reasoning))
    handler = _handlers.get(cache_key)
    if handler is None:
        handler = DefaultRequestHandler(
            agent_executor=OhAgentExecutor(
                row,
                user_id=end_user.id,
                api_key_id=key.id,
                can_control_reasoning=bool(key.can_control_reasoning),
            ),
            task_store=OhPipelineTaskStore(row.id),
            agent_card=build_agent_card(row, base_url),
        )
        _handlers[cache_key] = handler
    return handler


async def _a2a_task_row(task_id: str) -> A2aTask | None:
    async with SessionLocal() as session:
        return (
            await session.execute(select(A2aTask).where(A2aTask.task_id == task_id))
        ).scalar_one_or_none()


async def _run_id_for_task(task_id: str) -> str | None:
    row = await _a2a_task_row(task_id)
    return row.run_id if row is not None else None


async def _upsert_a2a_task(
    task_id: str, run_id: str, context_id: str, scenario_id: str
) -> None:
    for _ in range(2):
        async with SessionLocal() as session:
            row = (
                await session.execute(select(A2aTask).where(A2aTask.task_id == task_id))
            ).scalar_one_or_none()
            if row is None:
                session.add(
                    A2aTask(
                        task_id=task_id,
                        run_id=run_id,
                        context_id=context_id or "",
                        scenario_id=scenario_id or "",
                        created_at=utcnow(),
                    )
                )
            else:
                row.run_id = run_id
                if context_id:
                    row.context_id = context_id
                if scenario_id:
                    row.scenario_id = scenario_id
            try:
                await session.commit()
                return
            except IntegrityError:
                await session.rollback()
    logger.warning("[a2a-bridge] upsert a2a task failed task_id={}", task_id)


async def _create_session_for_context(
    *,
    context_id: str,
    agent_id: str,
    scenario_id: str,
    user_id: str,
    api_key_id: str,
    title: str,
) -> str:
    """Create a ChatSession whose id matches the A2A contextId when possible."""
    preferred = (context_id or "").strip()
    session_id = preferred if 0 < len(preferred) <= 36 else new_id()
    async with SessionLocal() as session:
        existing = await session.get(ChatSession, session_id)
        if existing is not None:
            session_id = new_id()
        chat_session = ChatSession(
            id=session_id,
            agent_id=agent_id,
            scenario_id=scenario_id,
            title=(title or "新会话")[:200],
            user_id=user_id,
            api_key_id=api_key_id or None,
            external_user_id="",
            status="active",
            extra={},
            last_message_at=utcnow(),
        )
        session.add(chat_session)
        await session.commit()
    return session_id


class OhAgentExecutor:
    def __init__(
        self,
        row: A2aToolRow,
        *,
        user_id: str,
        api_key_id: str = "",
        can_control_reasoning: bool = False,
    ) -> None:
        self._row = row
        self._user_id = user_id
        self._api_key_id = api_key_id
        self._can_reason = can_control_reasoning

    async def execute(self, context, event_queue) -> None:
        from a2a.helpers import (
            new_task_from_user_message,
            new_text_artifact_update_event,
            new_text_status_update_event,
        )
        from a2a.types import TaskState

        text = context.get_user_input()
        message = context.message
        md = dict(message.metadata) if message is not None else {}
        level = str(md.get("reasoning_level") or "").strip()
        if not self._can_reason or level not in REASONING_LEVELS:
            level = ""
        try:
            depth = int(md.get("a2a_depth") or 0)
        except (TypeError, ValueError):
            depth = 0

        task_id = context.task_id or ""
        ctx_id = context.context_id or task_id
        task_sent = context.current_task is not None

        async def _ensure_initial_task(extra: dict[str, str] | None = None) -> None:
            nonlocal task_sent
            if task_sent:
                return
            task = new_task_from_user_message(message)
            task.id = task_id
            task.context_id = ctx_id
            for k, v in (extra or {}).items():
                task.metadata[k] = v
            await event_queue.enqueue_event(task)
            task_sent = True

        if depth >= 2:
            await _ensure_initial_task({"a2a_depth": str(depth + 1)})
            await event_queue.enqueue_event(
                new_text_status_update_event(
                    task_id, ctx_id, TaskState.TASK_STATE_REJECTED, "嵌套深度超限"
                )
            )
            return

        session_id = ctx_id
        if not await _session_usable(
            session_id, user_id=self._user_id, scenario_id=self._row.id
        ):
            session_id = await _create_session_for_context(
                context_id=ctx_id,
                agent_id=self._row.agent_id,
                scenario_id=self._row.id,
                user_id=self._user_id,
                api_key_id=self._api_key_id,
                title=text[:50],
            )

        params = chat_runs.RunParams(
            agent_id=self._row.agent_id,
            scenario_id=self._row.id,
            message=text,
            session_id=session_id,
            user_id=self._user_id,
            api_key_id=self._api_key_id,
            reasoning_level=level or None,
        )
        try:
            prepared = await chat_runs.start_run(_chat_service_cls(), params)
        except Exception as exc:  # noqa: BLE001 - surface as a failed A2A task
            await _ensure_initial_task({"a2a_depth": str(depth + 1)})
            await event_queue.enqueue_event(
                new_text_status_update_event(
                    task_id,
                    ctx_id,
                    TaskState.TASK_STATE_FAILED,
                    str(exc)[:200] or "执行失败",
                )
            )
            return

        run_id = prepared.run_public_id
        if task_sent:
            # Continuation: no initial Task event; persist the mapping to the new run.
            await _upsert_a2a_task(task_id, run_id, prepared.session_id, self._row.id)
        else:
            # New task: the initial Task carries run_id and DRH's task_store.save
            # persists the mapping (an earlier upsert would make DRH treat the
            # task as already existing and drop the initial Task).
            await _ensure_initial_task({"run_id": run_id, "a2a_depth": str(depth + 1)})
        await event_queue.enqueue_event(
            new_text_status_update_event(
                task_id, ctx_id, TaskState.TASK_STATE_WORKING, "任务已开始"
            )
        )

        reply_parts: list[str] = []
        artifact_started = False
        gen = chat_runs.subscribe(run_id)
        try:
            async for _seq, event, data in gen:
                if event == "step":
                    ev = new_text_status_update_event(
                        task_id,
                        ctx_id,
                        TaskState.TASK_STATE_WORKING,
                        str(data.get("summary") or data.get("title") or ""),
                    )
                    ev.metadata["kind"] = "step"
                    await event_queue.enqueue_event(ev)
                elif event == "thinking":
                    ev = new_text_status_update_event(
                        task_id,
                        ctx_id,
                        TaskState.TASK_STATE_WORKING,
                        str(data.get("text") or "")[:200],
                    )
                    ev.metadata["kind"] = "thinking"
                    await event_queue.enqueue_event(ev)
                elif event == "delta":
                    chunk = str(data.get("text") or "")
                    reply_parts.append(chunk)
                    await event_queue.enqueue_event(
                        new_text_artifact_update_event(
                            task_id,
                            ctx_id,
                            "reply",
                            chunk,
                            append=artifact_started,
                            artifact_id="reply",
                        )
                    )
                    artifact_started = True
                elif event in ("done", "error"):
                    state = (
                        TaskState.TASK_STATE_COMPLETED
                        if event == "done"
                        else TaskState.TASK_STATE_FAILED
                    )
                    if not reply_parts:
                        reply = await _final_reply(prepared.session_id)
                        await event_queue.enqueue_event(
                            new_text_artifact_update_event(
                                task_id,
                                ctx_id,
                                "reply",
                                reply,
                                append=False,
                                last_chunk=True,
                                artifact_id="reply",
                            )
                        )
                    await event_queue.enqueue_event(
                        new_text_status_update_event(
                            task_id,
                            ctx_id,
                            state,
                            "执行完成" if event == "done" else "执行失败",
                        )
                    )
                    return
        finally:
            await gen.aclose()

        await event_queue.enqueue_event(
            new_text_status_update_event(
                task_id, ctx_id, TaskState.TASK_STATE_FAILED, "执行失败"
            )
        )

    async def cancel(self, context, event_queue) -> None:
        from a2a.helpers import new_text_status_update_event
        from a2a.types import TaskState

        run_id = await _run_id_for_task(context.task_id)
        if run_id:
            try:
                await chat_runs.cancel(run_id)
            except Exception as exc:  # noqa: BLE001 - cancel must still answer
                logger.warning(
                    "[a2a-bridge] cancel run failed task={} err={}",
                    context.task_id,
                    str(exc)[:200],
                )
        await event_queue.enqueue_event(
            new_text_status_update_event(
                context.task_id,
                context.context_id or "",
                TaskState.TASK_STATE_CANCELED,
                "已取消",
            )
        )


class OhPipelineTaskStore:
    def __init__(self, scenario_id: str):
        self._scenario_id = scenario_id

    async def save(self, task, context) -> None:
        md = dict(task.metadata) if task is not None else {}
        run_id = str(md.get("run_id") or "")
        if run_id:
            await _upsert_a2a_task(
                task.id, run_id, task.context_id or "", self._scenario_id
            )

    async def get(self, task_id: str, context):
        from a2a.types import Artifact, Part, Task, TaskState, TaskStatus

        row = await _a2a_task_row(task_id)
        if row is None:
            return None
        snap = await _safe_snapshot(row.run_id)
        status = str((snap or {}).get("status") or "running")
        state = {
            "running": TaskState.TASK_STATE_WORKING,
            "done": TaskState.TASK_STATE_COMPLETED,
            "error": TaskState.TASK_STATE_FAILED,
            "aborted": TaskState.TASK_STATE_CANCELED,
        }.get(status, TaskState.TASK_STATE_WORKING)
        session_id = str((snap or {}).get("session_id") or "") or row.context_id
        reply = await _final_reply(session_id) if session_id else ""
        task = Task(
            id=task_id,
            context_id=row.context_id or session_id,
            status=TaskStatus(state=state),
        )
        if reply:
            task.artifacts.append(
                Artifact(
                    artifact_id="reply", name="reply", parts=[Part(text=reply)]
                )
            )
        return task

    async def delete(self, task_id: str, context) -> None:
        return None

    async def list(self, params, context):
        from a2a.types import ListTasksResponse

        return ListTasksResponse()
