"""Scenario-exposed MCP tools: run/submit a scenario plus a task-status tool."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from loguru import logger
from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import McpToolDefinition
from app.mcp.runtime import current_actor, current_nested_depth, use_nested_depth
from app.models.agent import Agent, AgentScenario
from app.models.base import utcnow
from app.models.session import ChatSession
from app.services import agent_tool_tasks, chat_runs
from app.services.mcp_expose import (
    build_scenario_tool_definition,
    build_status_tool_definition,
    normalize_mcp_expose_config,
)
from app.services.sessions import SessionRepository

TASK_TTL = timedelta(hours=24)
MAX_NESTED_DEPTH = 2


@dataclass(frozen=True)
class ScenarioToolRow:
    id: str
    agent_id: str
    agent_name: str
    agent_description: str
    name: str
    description: str
    system_prompt: str
    title: str
    tool_description: str
    slug: str


_loader: Callable[[], Awaitable[list[ScenarioToolRow]]] | None = None
_definitions: dict[str, McpToolDefinition] = {}
_refresh_task: asyncio.Task[None] | None = None
_service_cls: type | None = None
_last_rows: list[ScenarioToolRow] | None = None


def _chat_service_cls() -> type:
    if _service_cls is not None:
        return _service_cls
    from app.services.chat import ChatService

    return ChatService


async def _run_created_at(task_id: str):
    async with SessionLocal() as session:
        run = await SessionRepository(session).get_run_by_public_id(task_id)
        return run.created_at if run is not None else None


async def _register_task(task_id: str, scenario_id: str) -> None:
    created_at = await _run_created_at(task_id) or utcnow()
    async with SessionLocal() as session:
        await agent_tool_tasks.register(
            session,
            task_id=task_id,
            scenario_id=scenario_id,
            expires_at=created_at + TASK_TTL,
        )


async def _consume_task(task_id: str, user_id: str) -> bool:
    async with SessionLocal() as session:
        return await agent_tool_tasks.consume(
            session, task_id=task_id, consumer_user_id=user_id, now=utcnow()
        )


async def _session_usable(session_id: str, *, user_id: str, scenario_id: str) -> bool:
    async with SessionLocal() as session:
        chat_session = await session.get(ChatSession, session_id)
    if chat_session is None:
        return False
    if (chat_session.user_id or "") != user_id:
        return False
    return (chat_session.scenario_id or "") == scenario_id


def _handler(row: ScenarioToolRow, *, wait_for_result: bool):
    async def handle(arguments: dict[str, Any] | None) -> dict[str, Any]:
        actor = current_actor()
        if actor is None or not actor.user_id:
            return tool_error("缺少调用方用户上下文")
        if actor.scenario_id and actor.scenario_id == row.id:
            return tool_error("场景不能调用自身暴露的工具")
        if current_nested_depth() >= MAX_NESTED_DEPTH:
            return tool_error("场景调用嵌套层数超过上限（2 层）")

        args = arguments or {}
        message = str(args.get("message") or "").strip()
        if not message:
            return tool_error("message 不能为空")
        session_id = str(args.get("session_id") or "").strip()
        if session_id and not await _session_usable(
            session_id, user_id=actor.user_id, scenario_id=row.id
        ):
            return tool_error("指定的会话不存在或不属于当前用户/场景")

        params = chat_runs.RunParams(
            agent_id=row.agent_id,
            scenario_id=row.id,
            message=message,
            session_id=session_id,
            user_id=actor.user_id,
            # 发布组外部调用：新会话归属到调用 Key，用量计入该 Key 的 Agent 口径；续聊沿用会话原归属。
            api_key_id=actor.api_key_id if actor.source == "mcp" and not session_id else "",
        )
        depth = current_nested_depth()
        try:
            with use_nested_depth(depth + 1):
                prepared = await chat_runs.start_run(_chat_service_cls(), params)
        except Exception as exc:  # noqa: BLE001 - tool failures are data
            return tool_error(f"场景执行失败：{str(exc)[:200]}")

        task_id = prepared.run_public_id
        await _register_task(task_id, row.id)

        if not wait_for_result:
            return tool_ok(
                "任务已创建，稍后可用 ag_task_status 按 task_id 查询结果。",
                {
                    "task_id": task_id,
                    "session_id": prepared.session_id,
                    "status": "running",
                    "usable": True,
                },
            )

        timeout = float(settings.agent_tool_sync_timeout_seconds)
        try:
            outcome = await asyncio.wait_for(
                chat_runs.wait(task_id), timeout=timeout
            )
        except asyncio.TimeoutError:
            return tool_error(
                f"场景执行超时（超过 {int(timeout)} 秒），任务仍在后台执行中。"
                f"请稍后用 ag_task_status 按 run_id 查询结果。run_id={task_id}",
                {"run_id": task_id, "session_id": prepared.session_id, "status": "running"},
            )

        if outcome.status == "done":
            result = outcome.result
            reply = (result.reply if result is not None else "") or ""
            structured = {
                "run_id": task_id,
                "session_id": prepared.session_id,
                "status": "done",
                "reply": reply,
                "usage": (result.usage if result is not None else {}) or {},
            }
            if not reply.strip():
                return tool_ok(
                    "场景已执行完成，但没有生成回复内容", structured, usable=False
                )
            await _consume_task(task_id, actor.user_id)
            return tool_ok(reply, structured, usable=True)
        if outcome.status == "unknown":
            # The run finished so fast its broker was already evicted; read the
            # persisted state instead of reporting a spurious failure.
            snap = await _safe_snapshot(task_id)
            if snap is not None and snap.get("status") == "done":
                reply = await _final_reply(prepared.session_id)
                await _consume_task(task_id, actor.user_id)
                structured = {
                    "run_id": task_id,
                    "session_id": prepared.session_id,
                    "status": "done",
                    "reply": reply,
                    "usage": {},
                }
                if reply.strip():
                    return tool_ok(reply, structured, usable=True)
                return tool_ok(
                    "场景已执行完成，但没有生成回复内容", structured, usable=False
                )
            if snap is not None and snap.get("status") == "aborted":
                return tool_error("场景执行被中止，请重试")
            if snap is not None and snap.get("status") == "error":
                return tool_error(f"场景执行失败：{snap.get('error') or '未知错误'}")
        if outcome.status == "aborted":
            return tool_error("场景执行被中止，请重试")
        return tool_error(f"场景执行失败：{outcome.error or '未知错误'}")

    return handle


async def _safe_snapshot(task_id: str) -> dict[str, Any] | None:
    try:
        return await chat_runs.snapshot(task_id)
    except Exception:  # noqa: BLE001 - missing run is not a tool crash
        return None


async def _final_reply(session_id: str) -> str:
    async with SessionLocal() as session:
        messages = await SessionRepository(session).list_messages(session_id)
    for message in reversed(messages):
        if message.role == "assistant":
            return message.content or ""
    return ""


async def _status_handler(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        return tool_error("task_id 不能为空")

    async with SessionLocal() as session:
        row = await agent_tool_tasks.get_row(session, task_id)
    if row is None or row.consumed_at is not None:
        return tool_ok("任务不存在", {"status": "missing"}, usable=False)

    now = utcnow()
    if now > row.expires_at:
        async with SessionLocal() as session:
            announced = await agent_tool_tasks.announce_expired_once(
                session, task_id=task_id, now=now
            )
        if announced:
            return tool_ok("任务已过期（超过 24 小时）", {"status": "expired"}, usable=False)
        return tool_ok("任务不存在", {"status": "missing"}, usable=False)

    try:
        snap = await chat_runs.snapshot(task_id)
    except Exception:  # noqa: BLE001 - unknown run id
        return tool_ok("任务不存在", {"status": "missing"}, usable=False)

    status = str(snap.get("status") or "")
    session_id = str(snap.get("session_id") or "")
    if status == "running":
        return tool_ok(
            "任务执行中，请稍后再查询",
            {"status": "running", "session_id": session_id},
            usable=False,
        )
    if status not in {"done", "error", "aborted"}:
        return tool_ok("任务不存在", {"status": "missing"}, usable=False)

    consumer = current_actor()
    consumer_id = consumer.user_id if consumer is not None else ""
    if status == "done":
        reply = await _final_reply(session_id) if session_id else ""
        if not await _consume_task(task_id, consumer_id):
            return tool_ok("任务不存在", {"status": "missing"}, usable=False)
        return tool_ok(
            reply or "场景已执行完成，但没有生成回复内容",
            {"status": "done", "reply": reply, "session_id": session_id, "usable": True},
            usable=True,
        )

    if not await _consume_task(task_id, consumer_id):
        return tool_ok("任务不存在", {"status": "missing"}, usable=False)
    if status == "aborted":
        return tool_error(
            "任务已中止（服务重启或超时取消），请重新发起",
            {"status": "aborted", "session_id": session_id},
        )
    return tool_error(
        f"任务执行失败：{snap.get('error') or '未知错误'}",
        {"status": "error", "session_id": session_id},
    )


def build_definition(row: ScenarioToolRow, mode: str) -> McpToolDefinition:
    return build_scenario_tool_definition(
        slug=row.slug,
        mode=mode,
        title=row.title,
        description=row.tool_description,
        origin_name=row.name,
        handler=_handler(row, wait_for_result=(mode == "run")),
    )


async def load_scenario_tool_rows() -> list[ScenarioToolRow]:
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(AgentScenario, Agent)
                .join(Agent, Agent.id == AgentScenario.agent_id)
                .where(AgentScenario.is_active.is_(True))
                .order_by(AgentScenario.created_at.asc())
            )
        ).all()
    items: list[ScenarioToolRow] = []
    for scenario, agent in rows:
        cfg = normalize_mcp_expose_config(scenario.extra, strict=False)
        if not cfg["enabled"] or not cfg["tool_slug"]:
            continue
        items.append(
            ScenarioToolRow(
                id=scenario.id,
                agent_id=scenario.agent_id,
                agent_name=agent.name,
                agent_description=agent.description,
                name=scenario.name,
                description=scenario.description,
                system_prompt=scenario.system_prompt,
                title=cfg["title"] or scenario.name,
                tool_description=cfg["description"] or scenario.description,
                slug=cfg["tool_slug"],
            )
        )
    return items


async def refresh() -> bool:
    global _definitions, _last_rows
    loader = _loader
    if loader is None:
        return False
    try:
        rows = await loader()
    except Exception as exc:  # noqa: BLE001 - keep previous snapshot
        logger.warning(
            "[agent-scenario-tools] refresh failed, keeping previous snapshot: {}",
            str(exc)[:200],
        )
        return False
    definitions: dict[str, McpToolDefinition] = {}
    for row in rows:
        for mode in ("run", "submit"):
            try:
                definition = build_definition(row, mode)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[agent-scenario-tools] build {}_{} failed: {}", row.slug, mode, exc
                )
                continue
            if definition.id in definitions:
                logger.warning(
                    "[agent-scenario-tools] duplicate tool id {} (slug collision)",
                    definition.id,
                )
                continue
            definitions[definition.id] = definition
    if definitions:
        status_tool = build_status_tool_definition(_status_handler)
        definitions[status_tool.id] = status_tool
    _definitions = definitions
    if rows != _last_rows:
        _last_rows = list(rows)
        logger.info("[agent-scenario-tools] refreshed: {} tools", len(_definitions))
    return True


def definitions() -> tuple[McpToolDefinition, ...]:
    return tuple(_definitions.values())


def configure(
    loader: Callable[[], Awaitable[list[ScenarioToolRow]]] | None,
    service_cls: type | None = None,
) -> None:
    global _loader, _definitions, _service_cls, _last_rows
    _loader = loader
    _definitions = {}
    _last_rows = None
    if service_cls is not None:
        _service_cls = service_cls


async def _loop() -> None:
    while True:
        await asyncio.sleep(max(5, int(settings.agent_scenario_tool_refresh_seconds)))
        await refresh()


def start_refresh_loop() -> None:
    global _refresh_task
    if _refresh_task is None or _refresh_task.done():
        _refresh_task = asyncio.create_task(_loop())


async def stop_refresh_loop() -> None:
    global _refresh_task
    task, _refresh_task = _refresh_task, None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def reset_state_for_tests() -> None:
    global _loader, _definitions, _refresh_task, _service_cls, _last_rows
    _loader = None
    _definitions = {}
    _refresh_task = None
    _service_cls = None
    _last_rows = None