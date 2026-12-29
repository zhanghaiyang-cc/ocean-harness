from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from typing import Any

from loguru import logger
from sqlalchemy import select

from app.core import llm_registry
from app.core.config import settings
from app.core.database import SessionLocal
from app.mcp.tools.host_monitor import handle_host_disk, handle_host_memory
from app.models.base import utcnow
from app.models.end_user import EndUser
from app.models.end_user_account import EndUserAccount
from app.models.scheduled_task import ScheduledTask, ScheduledTaskEvent, ScheduledTaskResult
from app.pipeline.context import PipelineContext
from app.pipeline.orchestrator import HarnessPipeline
from app.services import email_audit, host_metrics, usage_alerts
from app.services.apps import ScenarioAppService
from app.services.end_user_accounts import account_block_message
from app.services.executor import McpToolExecutor
from app.services.reply_format_config import reply_format as reply_format_of
from app.services.scheduled_events import publish
from app.services.tool_bindings import ScenarioToolService


@dataclass
class ScheduledRunOutput:
    text: str = ""
    structured: Any = None
    model: str | None = None
    trace_id: str = ""
    route_trace: list[dict[str, Any]] = field(default_factory=list)


class NoOpSessionRepository:
    async def patch_session_metadata(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class ScheduledAgentRunner:
    """Run the normal pipeline without a ChatSession, history, memory or profile writes."""

    def __init__(self) -> None:
        self.last_output = ScheduledRunOutput()

    async def run(self, session: Any, task: ScheduledTask, result: ScheduledTaskResult) -> ScheduledRunOutput:
        from app.models.agent import Agent, AgentScenario

        agent = await session.get(Agent, task.agent_id)
        scenario = await session.get(AgentScenario, task.scenario_id)
        user = await session.get(EndUser, task.end_user_id)
        if agent is None or scenario is None or user is None:
            raise RuntimeError("task agent, scenario or user no longer exists")
        account = await session.get(EndUserAccount, user.id)
        blocked = account_block_message(account) if account is not None else None
        if blocked is not None:
            raise RuntimeError(blocked)
        if not agent.is_active or not scenario.is_active:
            raise RuntimeError("task agent or scenario is disabled")
        trace_id = uuid.uuid4().hex
        app_rules = await ScenarioAppService(session).enabled_rules(scenario.id)
        ctx = PipelineContext(
            scenario_id=scenario.id,
            agent_id=agent.id,
            session_id="",
            user_message=task.instruction,
            user_id=user.id,
            user_message_id=None,
            # Scheduled tasks intentionally do not load profile/memory or chat state.
            user_basic_info={},
            user_profile="",
            history_messages=[],
            attachments=[],
            image_urls=[],
            session_metadata={},
            system_prompt="\n\n".join(part for part in (agent.system_prompt, scenario.system_prompt) if part.strip()),
            scene_name=scenario.name,
            trace_id=trace_id,
            app_rules=app_rules,
            execution_mode="scheduled_task",
            reply_format=reply_format_of(scenario.extra),
        )
        executor = McpToolExecutor(
            session,
            actor_user_id=user.id,
            actor_api_key_id=task.api_key_id,
            actor_agent_id=agent.id,
            actor_scenario_id=scenario.id,
            actor_user_message=task.instruction,
            execution_mode="scheduled_task",
        )
        pipeline = HarnessPipeline(
            scenario_tool_service=ScenarioToolService(session),
            mcp_tool_executor=executor,
            session_repository=NoOpSessionRepository(),
            scenario_id=scenario.id,
        )
        resolved = llm_registry.resolve(llm_registry.CALL_POINT_REPLY_FINALIZER, scenario.id)
        model = (resolved.model_name if resolved else "") or agent.model or None
        self.last_output = ScheduledRunOutput(model=model, trace_id=trace_id)
        try:
            outcome = await pipeline.run(ctx)
        finally:
            self.last_output.route_trace = list(ctx.route_trace)
        if outcome is None:
            raise RuntimeError("scenario pipeline is not configured")
        if outcome.runtime_metadata.get("rule") == "pipeline_exception":
            raise RuntimeError(str(outcome.runtime_metadata.get("reason") or "pipeline failed"))
        return ScheduledRunOutput(
            text=outcome.final_reply or "\n".join(segment.reply for segment in outcome.segments),
            structured={"action": outcome.action, "toolResults": outcome.tool_results},
            model=model,
            trace_id=trace_id,
            route_trace=ctx.route_trace,
        )


async def run_inspection(task: ScheduledTask, _result: ScheduledTaskResult) -> ScheduledRunOutput:
    checks = list(task.inspection_checks_json or [])
    rows: list[dict[str, Any]] = []
    for check in checks:
        kind = str(check.get("type") or "")
        try:
            if kind == "memory":
                envelope = await handle_host_memory({"top": 0})
                data = envelope.get("structuredContent") or {}
            elif kind == "disk":
                envelope = await handle_host_disk({})
                data = envelope.get("structuredContent") or {}
            elif kind == "load":
                data = {"load": host_metrics.load_average(), "uptimeSeconds": await host_metrics.uptime_seconds()}
            elif kind == "systemd":
                snapshot = await host_metrics.service_snapshot(include_stopped=True)
                wanted = set(check.get("units") or [])
                units = [item for item in snapshot["systemd"].get("units", []) if item.get("name") in wanted]
                data = {"available": snapshot["systemd"].get("available", False), "units": units}
                if snapshot["systemd"].get("error"):
                    data["error"] = snapshot["systemd"]["error"]
            else:
                raise RuntimeError(f"unsupported inspection check: {kind}")
            rows.append({"type": kind, "status": "success", "data": data})
        except Exception as exc:  # noqa: BLE001 - one check must not discard the others
            rows.append({"type": kind, "status": "failed", "error": str(exc)[:500]})
    lines = []
    for row in rows:
        detail = json.dumps(row.get("data", row.get("error", "")), ensure_ascii=False, default=str)
        lines.append(f"{row['type']}: {row['status']}\n{detail}")
    text = "\n".join(lines)
    return ScheduledRunOutput(text=text, structured={"checks": rows}, model=None)


async def send_result_email(session: Any, result: ScheduledTaskResult, task: ScheduledTask) -> None:
    if result.status not in {"success", "failed"} or not task.email_enabled:
        result.email_status = "disabled"
        return
    user = await session.get(EndUser, task.end_user_id)
    profile_email = str((user.basic_info or {}).get("email") or "").strip() if user else ""
    recipient = task.email_to.strip() or profile_email
    if not recipient:
        result.email_status = "skipped"
        result.email_error = "no recipient configured"
        return
    result.email_status = "sending"
    result.email_error = ""
    finished = result.finished_at or utcnow()
    summary = (result.result_text or result.error or "")[:3000]
    abnormal = []
    structured = result.structured_result_json
    if isinstance(structured, dict):
        abnormal = [item for item in structured.get("checks", []) if item.get("status") == "failed"]
    body = (
        f"任务：{result.task_name}\n计划时间：{result.scheduled_for.isoformat()}Z\n"
        f"完成时间：{finished.isoformat()}Z\n状态：{result.status}\n"
        f"摘要：{summary}\n巡检异常项：{json.dumps(abnormal, ensure_ascii=False) if abnormal else '无'}\n"
        f"Trace：{result.trace_id or '-'}"
    )
    subject = f"[定时任务{('成功' if result.status == 'success' else '失败')}] {result.task_name}"
    audit = await email_audit.record(
        session,
        sender=settings.smtp_from or settings.smtp_username,
        recipient=recipient,
        subject=subject,
        body=body,
        template_id="scheduled_task_result",
        source="system",
        triggered_by=None,
    )
    result.email_audit_id = audit.id
    # Persist sending + audit before crossing the process/network boundary.
    await session.commit()
    ok, error = await asyncio.to_thread(usage_alerts._smtp_send, {"recipients": recipient}, subject=subject, body=body)
    if ok:
        result.email_status = "sent"
        await email_audit.mark(session, audit.id, "success")
    else:
        result.email_status = "failed"
        result.email_error = error or "SMTP send failed"
        await email_audit.mark(session, audit.id, "failed", error=result.email_error)


async def execute_result(result_id: str, *, agent_runner: Any | None = None) -> None:
    """Execute one already-claimed result in an isolated coroutine/session."""
    async with SessionLocal() as session:
        result = await session.get(ScheduledTaskResult, result_id)
        if result is None or result.status != "running":
            return
        task = await session.get(ScheduledTask, result.task_id)
        if task is None:
            return
        output = ScheduledRunOutput()
        try:
            runner = agent_runner or ScheduledAgentRunner()
            coroutine = (
                run_inspection(task, result) if task.task_type == "inspection" else runner.run(session, task, result)
            )
            output = await asyncio.wait_for(coroutine, timeout=settings.scheduled_task_timeout_seconds)
            result.status = "success"
            result.result_text = output.text
            result.structured_result_json = output.structured
        except TimeoutError:
            if task.task_type != "inspection":
                output = getattr(runner, "last_output", output)
            result.status = "failed"
            result.error = f"执行超时（{settings.scheduled_task_timeout_seconds:g} 秒）"
        except Exception as exc:  # noqa: BLE001 - result failures are isolated by design
            if task.task_type != "inspection":
                output = getattr(runner, "last_output", output)
            logger.warning("scheduled task failed task={} result={} error={}", task.id, result.id, exc)
            result.status = "failed"
            result.error = str(exc)[:4000]
        result.model = output.model
        result.trace_id = output.trace_id
        result.route_trace_json = output.route_trace
        result.finished_at = utcnow()
        task.last_run_at = result.finished_at
        if task.repeat_type == "once" and task.status == "enabled":
            task.status = "expired"
            task.next_run_at = None
        session.add(
            ScheduledTaskEvent(
                end_user_id=result.end_user_id,
                task_id=result.task_id,
                result_id=result.id,
                event_type="result_completed",
            )
        )
        await session.flush()
        event = (
            await session.execute(select(ScheduledTaskEvent).where(ScheduledTaskEvent.result_id == result.id))
        ).scalar_one()
        await session.commit()
        publish(event)
        try:
            await send_result_email(session, result, task)
            await session.commit()
        except Exception as exc:  # noqa: BLE001 - email must never change execution status
            await session.rollback()
            logger.warning("scheduled result email failed result={} error={}", result.id, exc)
            result.email_status = "failed"
            result.email_error = str(exc)[:1000]
            await session.commit()
