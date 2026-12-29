"""A2A remote-agent tools: expose other scenarios as callable tools."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from loguru import logger
from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.mcp.agent_scenario_tools import (
    MAX_NESTED_DEPTH,
    _chat_service_cls,
    _consume_task,
    _final_reply,
    _register_task,
    _session_usable,
)
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import McpToolDefinition
from app.mcp.runtime import (
    current_a2a_projection,
    current_actor,
    current_nested_depth,
    use_nested_depth,
)
from app.models.a2a_binding_config import A2aBindingConfig
from app.models.agent import Agent, AgentScenario
from app.services import chat_runs
from app.services.a2a_expose import (
    REASONING_LEVELS,
    a2a_tool_id,
    build_a2a_definition,
    normalize_a2a_expose_config,
)


@dataclass(frozen=True)
class A2aToolRow:
    id: str
    agent_id: str
    agent_name: str
    scenario_name: str
    title: str
    description: str
    agent_slug: str
    tool_id: str


_loader: Callable[[], Awaitable[list[A2aToolRow]]] | None = None
_definitions: dict[str, McpToolDefinition] = {}
_refresh_task: asyncio.Task[None] | None = None
_fingerprints: dict[str, tuple[str, str, str]] = {}
_last_rows: list[A2aToolRow] | None = None


async def _binding_default_level(scenario_id: str, tool_id: str) -> str:
    if not scenario_id or not tool_id:
        return ""
    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(A2aBindingConfig).where(
                    A2aBindingConfig.scenario_id == scenario_id,
                    A2aBindingConfig.tool_id == tool_id,
                )
            )
        ).scalar_one_or_none()
    return row.default_reasoning_level if row is not None else ""


def _handler(row: A2aToolRow):
    async def handle(arguments: dict[str, Any] | None) -> dict[str, Any]:
        actor = current_actor()
        if actor is None or not actor.user_id:
            return tool_error("缺少调用方用户上下文")
        if actor.scenario_id and actor.scenario_id == row.id:
            return tool_error("场景不能调用自身暴露的 Agent")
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
        level = str(args.get("reasoning_level") or "").strip()
        if level and level not in REASONING_LEVELS:
            return tool_error("reasoning_level 仅支持 off/low/medium/high")
        if not level:
            caller = actor.scenario_id
            level = await _binding_default_level(caller, row.tool_id) if caller else ""
        params = chat_runs.RunParams(
            agent_id=row.agent_id,
            scenario_id=row.id,
            message=message,
            session_id=session_id,
            user_id=actor.user_id,
            reasoning_level=level or None,
        )
        depth = current_nested_depth()
        try:
            with use_nested_depth(depth + 1):
                prepared = await chat_runs.start_run(_chat_service_cls(), params)
        except Exception as exc:  # noqa: BLE001
            return tool_error(f"远程 Agent 执行失败：{str(exc)[:200]}")
        task_id = prepared.run_public_id
        await _register_task(task_id, row.id)
        proj = current_a2a_projection()
        timeout = float(settings.a2a_sync_timeout_seconds)
        try:
            reply, status = await asyncio.wait_for(
                _follow(task_id, prepared.session_id, proj, row.title), timeout=timeout
            )
        except TimeoutError:
            return tool_ok(
                f"远程 Agent 仍在执行，已转后台任务。请稍后用 ag_task_status 按 task_id 查询结果。task_id={task_id}",
                {
                    "task_id": task_id,
                    "session_id": prepared.session_id,
                    "status": "running",
                    "usable": True,
                },
            )
        if status == "ok":
            await _consume_task(task_id, actor.user_id)
            if not reply.strip():
                return tool_ok(
                    "远程 Agent 已执行完成，但没有生成回复内容",
                    {"task_id": task_id, "status": "done"},
                    usable=False,
                )
            return tool_ok(
                reply,
                {
                    "task_id": task_id,
                    "session_id": prepared.session_id,
                    "status": "done",
                    "reply": reply,
                },
                usable=True,
            )
        return tool_error(
            f"远程 Agent 执行失败（{status}）",
            {"task_id": task_id, "status": status},
        )

    return handle


async def _follow(
    task_id: str, session_id: str, proj, remote_title: str
) -> tuple[str, str]:
    reply_parts: list[str] = []
    started = time.monotonic()
    gen = chat_runs.subscribe(task_id)
    try:
        async for seq, event, data in gen:
            if proj is not None:
                if event == "step":
                    proj(
                        {
                            "stage": "a2a",
                            "running": True,
                            "step_id": f"a2a:{task_id}",
                            "tool": remote_title,
                            "summary": data.get("summary") or data.get("title") or "",
                        }
                    )
                elif event == "thinking":
                    proj(
                        {
                            "stage": "a2a_thinking",
                            "running": True,
                            "step_id": f"a2a_think:{seq}",
                            "summary": str(data.get("text") or "")[:200],
                        }
                    )
            if event == "delta":
                reply_parts.append(str(data.get("text") or ""))
            if event in ("done", "error"):
                status = "ok" if event == "done" else "failed"
                if proj is not None:
                    proj(
                        {
                            "stage": "a2a",
                            "status": status,
                            "step_id": f"a2a:{task_id}",
                            "tool": remote_title,
                            "duration_ms": int((time.monotonic() - started) * 1000),
                            "summary": (
                                "远程 Agent 执行完成"
                                if event == "done"
                                else "远程 Agent 执行失败"
                            ),
                        }
                    )
                reply = "".join(reply_parts)
                if not reply:
                    reply = await _final_reply(session_id)
                return reply, status
        return "", "failed"
    finally:
        await gen.aclose()


async def load_a2a_tool_rows() -> list[A2aToolRow]:
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(AgentScenario, Agent)
                .join(Agent, Agent.id == AgentScenario.agent_id)
                .where(AgentScenario.is_active.is_(True))
                .order_by(AgentScenario.created_at.asc())
            )
        ).all()
    items: list[A2aToolRow] = []
    for scenario, agent in rows:
        cfg = normalize_a2a_expose_config(scenario.extra, strict=False)
        if not cfg["enabled"] or not cfg["agent_slug"]:
            continue
        items.append(
            A2aToolRow(
                id=scenario.id,
                agent_id=scenario.agent_id,
                agent_name=agent.name,
                scenario_name=scenario.name,
                title=cfg["title"] or scenario.name,
                description=cfg["description"] or scenario.description,
                agent_slug=cfg["agent_slug"],
                tool_id=a2a_tool_id(cfg["agent_slug"]),
            )
        )
    return items


async def refresh() -> bool:
    global _definitions, _fingerprints, _last_rows
    loader = _loader
    if loader is None:
        return False
    try:
        rows = await loader()
    except Exception as exc:  # noqa: BLE001 - keep previous snapshot
        logger.warning(
            "[a2a-tools] refresh failed, keeping previous snapshot: {}",
            str(exc)[:200],
        )
        return False
    definitions: dict[str, McpToolDefinition] = {}
    fingerprints: dict[str, tuple[str, str, str]] = {}
    for row in rows:
        try:
            definition = build_a2a_definition(row)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[a2a-tools] build {} failed: {}", row.tool_id, exc)
            continue
        if definition.id in definitions:
            logger.warning("[a2a-tools] duplicate tool id {}", definition.id)
            continue
        definitions[definition.id] = definition
        fingerprints[row.agent_slug] = (row.agent_id, row.title, row.description)
    if definitions:
        from app.mcp.agent_scenario_tools import _status_handler
        from app.services.mcp_expose import build_status_tool_definition

        status_tool = build_status_tool_definition(_status_handler)
        definitions[status_tool.id] = status_tool
    changed = [
        slug
        for slug, fp in _fingerprints.items()
        if slug not in fingerprints or fingerprints[slug] != fp
    ]
    _definitions = definitions
    _fingerprints = fingerprints
    if changed:
        try:
            from app.services import a2a_bridge

            for slug in changed:
                a2a_bridge.invalidate(slug)
        except Exception as exc:  # noqa: BLE001 - cache invalidation never blocks refresh
            logger.warning("[a2a-tools] bridge invalidate failed: {}", str(exc)[:200])
    if rows != _last_rows:
        _last_rows = list(rows)
        logger.info("[a2a-tools] refreshed: {} tools", len(_definitions))
    return True


def definitions() -> tuple[McpToolDefinition, ...]:
    return tuple(_definitions.values())


def configure(
    loader: Callable[[], Awaitable[list[A2aToolRow]]] | None,
) -> None:
    global _loader, _definitions, _fingerprints, _last_rows
    _loader = loader
    _definitions = {}
    _fingerprints = {}
    _last_rows = None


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
    global _loader, _definitions, _refresh_task, _fingerprints, _last_rows
    _loader = None
    _definitions = {}
    _refresh_task = None
    _fingerprints = {}
    _last_rows = None
