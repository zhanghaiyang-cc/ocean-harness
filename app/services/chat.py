from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from loguru import logger

from app.core import langfuse, llm_registry
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.core.llm import (
    LLMNotConfigured,
    get_chat_model,
    routing_factory,
    with_reasoning_override,
)
from app.core.reasoning_sink import install_reasoning_sink, reset_reasoning_sink
from app.core.usage import (
    begin_request_scope,
    end_request_scope,
    flush_scope_safely,
    flush_usage,
    usage_payload,
)
from app.mcp.models import PIPELINE_PLUGIN_SLOT_ORDER
from app.mcp.registry import MCP_TOOLS
from app.models.agent import Agent, AgentScenario
from app.models.base import utcnow
from app.models.end_user import EndUser
from app.models.session import ChatSession
from app.pipeline.context import (
    ACTION_HANDOFF,
    ACTION_REFUSE,
    FALLBACK_REPLY,
    PipelineContext,
    ReplySegment,
    terminal_to_dict,
)
from app.pipeline.display import (
    ReasoningCollector,
    marks_tool_execution,
    project_step,
    project_step_running,
)
from app.pipeline.evidence import build_turn_evidence
from app.pipeline.orchestrator import PIPELINE_NAME, HarnessPipeline
from app.pipeline.stages import stage_display_title
from app.services import attachments as attachments_service
from app.services import vault as vault_service
from app.services import vision as vision_service
from app.services.agents import AgentService
from app.services.apps import ScenarioAppService
from app.services.chat_trace import report_chat_trace
from app.services.display_config import display_enabled
from app.services.end_users import EndUserService
from app.services.enterprises import (
    enterprise_public,
    get_binding,
    resolve_current_enterprise,
)
from app.services.executor import McpToolExecutor
from app.services.handoff_cases import HandoffCaseService
from app.services.pipeline_checkpoints import append_checkpoint
from app.services.reply_format_config import reply_format as reply_format_of
from app.services.scenarios import ScenarioService
from app.services.session_state import parse_state, render_state_block
from app.services.sessions import SessionRepository
from app.services.terminal_config import terminal_mode as terminal_mode_of
from app.services.tool_bindings import ScenarioToolService
from app.services.trace_scores import TraceScoreService
from app.services.usage_alerts import evaluate_and_alert
from app.services.user_memory import render_execution_user_context

EmitFn = Callable[[str, dict[str, Any]], Awaitable[None]]

OPS_DATA_DISCIPLINE = """数据查询纪律：
- 统计数量、增长或趋势时，优先调用 ops_entity_count 等聚合工具，不要通过翻页列举明细来计数。
- 明细查询只取回答所需的少量记录（一般不超过 20 条），不要为了完整性反复翻页。
- 工具结果提示已截断或数据量过大时，先收窄筛选条件（时间、Agent、场景、关键词）或改用统计工具，不要重复拉取全量数据。"""


async def _noop_emit(_event: str, _data: dict[str, Any]) -> None:
    return None


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(content or "")


def _display_text(text: str) -> str:
    return (text or "").strip() or FALLBACK_REPLY


@dataclass
class ChatResult:
    session_id: str
    user_id: str = ""
    user_created: bool = False
    message_ids: list[int] = field(default_factory=list)
    reply: str = ""
    action: str = "reply"
    segments: list[dict[str, Any]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    duration_ms: int = 0
    scenario_id: str = ""
    pipeline: str = ""
    request_id: str = ""
    trace_id: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    terminal: dict[str, Any] | None = None
    enterprise_id: str = ""


@dataclass(frozen=True)
class PreparedRun:
    """Everything a worker needs to execute a turn after the HTTP response returned."""

    run_pk: int
    run_public_id: str
    session_id: str
    agent_id: str
    scenario_id: str
    user_id: str
    user_created: bool
    user_message_id: int
    message: str
    external_user_id: str
    api_key_id: str
    request_id: str
    trace_id: str
    reasoning_level: str = ""
    attachments: tuple[dict[str, Any], ...] = ()
    enterprise_id: str = ""


class ChatService:
    """Assembly point: scenario chats require all three pipeline plugins; only scenario-less agents run plain."""

    def __init__(
        self,
        session: Any,
        emit: EmitFn | None = None,
        emit_sync: Callable[[str, dict[str, Any]], None] | None = None,
        model_factory: Any = get_chat_model,
    ) -> None:
        self.session = session
        self.emit_fn = emit or _noop_emit
        self.emit_sync = emit_sync or (lambda _event, _data: None)
        self.model_factory = model_factory
        self.repo = SessionRepository(session)
        self.agent_service = AgentService(session)
        self.end_user_service = EndUserService(session)
        self.scenario_service = ScenarioService(session)
        self.app_service = ScenarioAppService(session)
        self.tool_service = ScenarioToolService(session)

    async def emit(self, event: str, data: dict[str, Any]) -> None:
        try:
            await self.emit_fn(event, data)
        except Exception:  # noqa: BLE001 - a closed client must not break persistence
            pass

    async def prepare(
        self,
        *,
        agent_id: str,
        message: str,
        scenario_id: str = "",
        session_id: str = "",
        user_id: str = "",
        external_user_id: str = "",
        api_key_id: str = "",
        reasoning_level: str = "",
        attachments: list[dict[str, Any]] | None = None,
        enterprise_id: str = "",
        auto_enterprise_name: str = "",
        replace_user_message_id: int | None = None,
    ) -> PreparedRun:
        """Persist session/user message/run up-front so the turn survives a dropped client."""
        message = (message or "").strip()
        attachments = list(attachments or [])
        if not message and not attachments:
            raise ServiceError("message or attachments is required", 400)

        request_id = uuid.uuid4().hex
        trace_id = uuid.uuid4().hex if langfuse.is_configured() else ""

        agent = await self.agent_service.get(agent_id)
        if not agent.is_active:
            raise ServiceError("agent is disabled", 409)

        chat_session = await self.repo.get(session_id) if session_id else None
        if replace_user_message_id is not None and chat_session is None:
            raise ServiceError("replaceMessageId 只能用于已有会话", 400)
        if chat_session is not None and chat_session.agent_id != agent.id:
            raise ServiceError("session does not belong to this agent", 400)
        if (
            chat_session is not None
            and api_key_id
            and chat_session.api_key_id != api_key_id
        ):
            raise ServiceError("session not found", 404)

        scenario = await self._resolve_scenario(agent, scenario_id, chat_session)
        if (
            attachments
            and not (user_id or "").strip()
            and not (chat_session is not None and chat_session.user_id)
        ):
            raise ServiceError("附件必须指定用户", 400)
        end_user, user_created = await self._resolve_end_user(chat_session, user_id)
        company, _binding = await resolve_current_enterprise(
            self.session,
            scenario=scenario,
            end_user=end_user,
            request_enterprise_id=enterprise_id,
            session_enterprise_id=chat_session.enterprise_id
            if chat_session is not None
            else "",
            auto_enterprise_name=auto_enterprise_name,
        )
        company_id = company.id if company is not None else ""
        await self.end_user_service.record_agent_usage(end_user.id, agent.id)
        try:
            message = await vault_service.tokenize_text(
                self.session,
                message,
                owner_id=end_user.id,
                api_key_id=api_key_id or (chat_session.api_key_id if chat_session else None),
                source_kind=vault_service.SOURCE_USER_INPUT,
            )
        except vault_service.VaultKeyMissing as exc:
            raise ServiceError("敏感信息加密未配置，无法处理该消息", 503) from exc
        normalized_attachments = (
            await attachments_service.read_meta(end_user.id, attachments)
            if attachments
            else []
        )
        if chat_session is None:
            title = (
                message[:50]
                or (str(normalized_attachments[0].get("name") or "") if normalized_attachments else "")
                or "新会话"
            )
            chat_session = await self.repo.create(
                agent_id=agent.id,
                scenario_id=scenario.id if scenario else None,
                title=title,
                user_id=end_user.id,
                api_key_id=api_key_id or None,
                external_user_id=external_user_id,
                enterprise_id=company_id or None,
            )
            welcome = (scenario.welcome_message or "").strip() if scenario else ""
            if welcome:
                await self.repo.append_message(
                    chat_session.id,
                    "assistant",
                    welcome,
                    content_type="welcome",
                    trace={"action": "welcome"},
                )
        else:
            running = await self.repo.running_run(chat_session.id)
            if running is not None:
                raise ServiceError(
                    f"上一轮仍在执行（run {running.public_id}），请等待完成或先停止",
                    409,
                )
            if scenario is not None and chat_session.scenario_id != scenario.id:
                chat_session.scenario_id = scenario.id
            if chat_session.user_id != end_user.id:
                chat_session.user_id = end_user.id
            if (chat_session.enterprise_id or "") != (company_id or ""):
                chat_session.enterprise_id = company_id or None
            if external_user_id and not chat_session.external_user_id:
                chat_session.external_user_id = external_user_id
            await self.session.flush()

        if replace_user_message_id is not None:
            previous = await self.repo.get_message(replace_user_message_id)
            if (
                previous is not None
                and previous.session_id == chat_session.id
                and chat_session.title
                and chat_session.title == previous.content[:50]
            ):
                chat_session.title = message[:50] or chat_session.title
            user_message = await self.repo.replace_last_user_message(
                chat_session.id,
                replace_user_message_id,
                message,
                attachments=normalized_attachments or None,
            )
        else:
            user_message = await self.repo.append_message(
                chat_session.id,
                "user",
                message,
                attachments=normalized_attachments or None,
            )
        run = await self.repo.create_run(
            session_id=chat_session.id,
            user_message_id=user_message.id,
            scenario_id=scenario.id if scenario else None,
            request_id=request_id,
            trace_id=trace_id,
        )
        await self.session.commit()
        return PreparedRun(
            run_pk=run.id,
            run_public_id=run.public_id,
            session_id=chat_session.id,
            agent_id=agent.id,
            scenario_id=scenario.id if scenario else "",
            user_id=end_user.id,
            user_created=user_created,
            user_message_id=user_message.id,
            message=message,
            external_user_id=external_user_id or chat_session.external_user_id,
            api_key_id=api_key_id or (chat_session.api_key_id or ""),
            request_id=request_id,
            trace_id=trace_id,
            reasoning_level=reasoning_level,
            attachments=tuple(normalized_attachments),
            enterprise_id=company_id,
        )

    async def execute(self, prepared: PreparedRun) -> ChatResult:
        """Run the prepared turn. Safe to call from a detached background task."""
        started = time.monotonic()
        started_at = utcnow()
        agent = await self.agent_service.get(prepared.agent_id)
        scenario = (
            await self.scenario_service.get(prepared.scenario_id)
            if prepared.scenario_id
            else None
        )
        chat_session = await self.repo.get(prepared.session_id)
        end_user = await self.end_user_service.get(prepared.user_id)
        session_id = chat_session.id

        scope, scope_token = begin_request_scope(
            request_id=prepared.request_id,
            agent_id=agent.id,
            scenario_id=scenario.id if scenario else "",
            session_id=session_id,
            external_user_id=prepared.external_user_id,
            end_user_id=end_user.id,
            api_key_id=prepared.api_key_id,
        )
        try:
            history = await self.repo.history(
                session_id,
                limit=settings.history_limit,
                before_id=prepared.user_message_id,
            )
            previous_evidence = await self.repo.last_assistant_evidence(
                session_id, before_id=prepared.user_message_id
            )
            system_prompt = await self._build_system_prompt(agent, scenario)
            await self.emit(
                "status",
                {
                    "stage": "context",
                    "message": "已加载 agent / scenario / 历史上下文",
                    "session_id": session_id,
                    "scenario": scenario.name if scenario else "",
                },
            )

            signed_attachments = attachments_service.sign_many(
                list(prepared.attachments)
            )
            result = await self._dispatch(
                agent,
                scenario,
                chat_session,
                prepared.message,
                history,
                system_prompt,
                request_id=prepared.request_id,
                trace_id=prepared.trace_id,
                end_user=end_user,
                previous_evidence=previous_evidence,
                user_message_id=prepared.user_message_id,
                attachments=signed_attachments,
                reasoning_level=prepared.reasoning_level,
                run_pk=prepared.run_pk,
            )
            await self.repo.touch(session_id)
            result.session_id = session_id
            result.user_id = end_user.id
            result.user_created = prepared.user_created
            result.duration_ms = int((time.monotonic() - started) * 1000)
            result.request_id = prepared.request_id
            result.trace_id = prepared.trace_id
            result.enterprise_id = prepared.enterprise_id
            if scope is not None:
                scope.pipeline = result.pipeline
                scope.action = result.action
            await self._update_run(prepared.run_pk, result, status="done")
            await self.session.commit()
            if settings.state_enabled and not result.terminal:
                from app.services.memory_tasks import spawn as spawn_task
                from app.services.session_state import extract_session_state

                spawn_task(
                    extract_session_state(prepared.session_id, prepared.user_message_id),
                    name=f"state-extract:{prepared.session_id}",
                )
            await self._flush_usage(scope, result.message_ids, result.duration_ms)
            result.usage = usage_payload(scope) if scope is not None else {}
            await report_chat_trace(
                trace_id=prepared.trace_id,
                started_at=started_at,
                duration_ms=result.duration_ms,
                request_id=prepared.request_id,
                user_input=prepared.message,
                reply=result.reply,
                action=result.action,
                pipeline=result.pipeline,
                agent_id=agent.id,
                scenario_id=scenario.id if scenario else "",
                session_id=chat_session.id,
                user_id=end_user.id,
                route_trace=result.trace,
                scope=scope,
            )
            return result
        except asyncio.CancelledError:
            await self._abort_run(prepared, scope, started, "aborted", "本轮已取消")
            raise
        except Exception as exc:
            await self._abort_run(prepared, scope, started, "error", str(exc)[:500])
            raise
        finally:
            end_request_scope(scope_token)

    async def run(
        self,
        *,
        agent_id: str,
        message: str,
        scenario_id: str = "",
        session_id: str = "",
        user_id: str = "",
        external_user_id: str = "",
        api_key_id: str = "",
        reasoning_level: str = "",
        attachments: list[dict[str, Any]] | None = None,
    ) -> ChatResult:
        prepared = await self.prepare(
            agent_id=agent_id,
            message=message,
            scenario_id=scenario_id,
            session_id=session_id,
            user_id=user_id,
            external_user_id=external_user_id,
            api_key_id=api_key_id,
            reasoning_level=reasoning_level,
            attachments=attachments,
        )
        return await self.execute(prepared)

    async def _update_run(self, run_pk: int, result: ChatResult, *, status: str) -> None:
        run = await self.repo.get_run(run_pk)
        if run is None:
            return
        run.status = status
        run.pipeline = result.pipeline
        run.action = result.action
        run.message_id = result.message_ids[0] if result.message_ids else None
        if result.trace_id:
            run.trace_id = result.trace_id
        run.route_trace = result.trace
        run.terminal = result.terminal
        run.duration_ms = result.duration_ms
        run.finished_at = utcnow()

    async def _abort_run(
        self,
        prepared: PreparedRun,
        scope: Any,
        started: float,
        status: str,
        error: str,
    ) -> None:
        duration_ms = int((time.monotonic() - started) * 1000)
        try:
            await self.session.rollback()
        except Exception:  # noqa: BLE001 - the session may already be closing
            pass
        if scope is not None:
            scope.status = status
            scope.error = error
        try:
            async with SessionLocal() as fresh:
                run = await SessionRepository(fresh).get_run(prepared.run_pk)
                if run is not None and run.status == "running":
                    run.status = status
                    run.error = error[:500]
                    run.duration_ms = duration_ms
                    run.finished_at = utcnow()
                await fresh.commit()
        except Exception as exc:  # noqa: BLE001 - terminal state is best effort
            logger.warning(
                "[chat] mark run {} {} failed: {}",
                prepared.run_public_id,
                status,
                str(exc)[:200],
            )
        try:
            async with SessionLocal() as usage_session:
                await flush_scope_safely(usage_session, scope, duration_ms=duration_ms)
        except Exception as exc:  # noqa: BLE001 - statistics must never mask the failure
            logger.warning(
                "[usage] flush failed request_id={} err={}",
                prepared.request_id,
                str(exc)[:200],
            )
        try:
            await evaluate_and_alert(scope)
        except Exception as exc:  # noqa: BLE001 - alerts are best effort
            logger.warning(
                "[usage] budget evaluate failed request_id={} err={}",
                prepared.request_id,
                str(exc)[:200],
            )

    async def _flush_usage(self, scope, message_ids: list[int], duration_ms: int) -> None:
        if scope is None:
            return
        try:
            message_id = message_ids[0] if message_ids else None
            await flush_usage(
                self.session,
                scope,
                message_id=message_id,
                finished_at=utcnow(),
                duration_ms=duration_ms,
            )
            await self.session.commit()
        except Exception as exc:  # noqa: BLE001 - statistics must never break chat
            await self.session.rollback()
            logger.warning(
                "[usage] flush failed request_id={} err={}",
                scope.request_id,
                str(exc)[:200],
            )
        try:
            await evaluate_and_alert(scope)
        except Exception as exc:  # noqa: BLE001 - alerts are best-effort
            logger.warning(
                "[usage] budget evaluate failed request_id={} err={}",
                scope.request_id,
                str(exc)[:200],
            )

    async def _resolve_scenario(
        self,
        agent: Agent,
        scenario_id: str,
        chat_session: ChatSession | None,
    ) -> AgentScenario | None:
        if scenario_id:
            scenario = await self.scenario_service.get(scenario_id)
            if scenario.agent_id != agent.id:
                raise ServiceError("scenario does not belong to this agent", 400)
            if (
                chat_session is not None
                and chat_session.scenario_id
                and chat_session.scenario_id != scenario.id
            ):
                raise ServiceError(
                    "会话不支持中途切换场景或 Agent，请新建会话", 400
                )
            return scenario
        if chat_session is not None and chat_session.scenario_id:
            return await self.scenario_service.get(chat_session.scenario_id)
        return await self.scenario_service.default_for_agent(agent.id)

    async def _resolve_end_user(
        self,
        chat_session: ChatSession | None,
        user_id: str,
    ) -> tuple[EndUser, bool]:
        requested = (user_id or "").strip()
        if chat_session is not None and chat_session.user_id:
            bound = await self.end_user_service.get_optional(chat_session.user_id)
            if bound is None:
                logger.warning(
                    "[chat] session {} references missing user {}",
                    chat_session.id,
                    chat_session.user_id,
                )
            elif requested and requested != bound.id:
                raise ServiceError("会话与用户不匹配", 409)
            else:
                return bound, False
        if requested:
            return await self.end_user_service.get(requested), False
        return await self.end_user_service.create_blank(), True

    async def _build_system_prompt(self, agent: Agent, scenario: AgentScenario | None) -> str:
        parts = [agent.system_prompt.strip()]
        if scenario is not None:
            parts.append(scenario.system_prompt.strip())
            bound_tools = await self.tool_service.list_bound_tool_ids(scenario.id)
            if any(
                tool_id.startswith(("ops_", "usage_")) for tool_id in bound_tools
            ) and not any("数据查询纪律" in part for part in parts):
                parts.append(OPS_DATA_DISCIPLINE)
        parts.append(vault_service.VAULT_PROMPT_GUIDE)
        return "\n\n".join(part for part in parts if part) or "你是一个通用助手，回答要准确、简洁。"

    async def _dispatch(
        self,
        agent: Agent,
        scenario: AgentScenario | None,
        chat_session: ChatSession,
        message: str,
        history: list[dict[str, str]],
        system_prompt: str,
        *,
        request_id: str = "",
        trace_id: str = "",
        end_user: EndUser | None = None,
        previous_evidence: dict[str, Any] | None = None,
        user_message_id: int | None = None,
        attachments: list[dict[str, Any]] | None = None,
        reasoning_level: str = "",
        run_pk: int = 0,
    ) -> ChatResult:
        vault_refs_block = (
            await vault_service.render_owner_refs(self.session, end_user.id)
            if end_user
            else ""
        )
        if scenario is None:
            execution_user_context = render_execution_user_context(
                end_user.profile if end_user else "",
                end_user.basic_info if end_user else {},
                max_chars=int(settings.execution_user_context_max_chars),
            )
            return await self._run_plain(
                agent,
                None,
                chat_session,
                message,
                history,
                system_prompt,
                request_id=request_id,
                trace_id=trace_id,
                attachments=attachments,
                reasoning_level=reasoning_level,
                vault_refs_block=vault_refs_block,
                user_message_id=user_message_id,
                user_context=execution_user_context,
            )
        await self._ensure_pipeline_plugins(scenario)
        return await self._run_pipeline(
            agent,
            scenario,
            chat_session,
            message,
            history,
            system_prompt,
            request_id=request_id,
            trace_id=trace_id,
            end_user=end_user,
            previous_evidence=previous_evidence,
            user_message_id=user_message_id,
            attachments=attachments,
            reasoning_level=reasoning_level,
            vault_refs_block=vault_refs_block,
            run_pk=run_pk,
        )

    async def _enrich_vision(
        self,
        attachments: list[dict[str, Any]],
        *,
        enabled: bool,
        call_point: str,
        scenario_id: str,
        turn_factory: Any,
        user_message: str,
        user_message_id: int | None = None,
        trace: Callable[..., None] | None = None,
    ) -> list[dict[str, Any]]:
        """Describe image attachments with the vision model so every stage sees text.

        The finalizer still receives the original images; this only adds a
        structured summary that is also persisted for later turns.
        """

        images = [item for item in attachments if item.get("kind") == "image"]
        limit = max(0, int(settings.chat_attachment_max_images))
        images = images[:limit]
        if not images or not enabled:
            return attachments
        if all(item.get("vision") for item in images):
            if trace is not None:
                trace("vision_stage_cached", images=len(images))
            return attachments
        started = time.monotonic()
        resolved = llm_registry.resolve(call_point, scenario_id)
        model_name = resolved.model_name if resolved else ""
        try:
            factory = routing_factory(
                turn_factory, call_point=call_point, scenario_id=scenario_id
            )
            payload = await vision_service.understand_images(
                factory(), images=images, user_message=user_message
            )
            filled = (
                vision_service.attach_results(attachments, payload)
                if payload is not None
                else 0
            )
            if trace is not None:
                trace(
                    "vision_stage_ok" if filled else "vision_stage_empty",
                    images=filled,
                    model=model_name,
                    latency_ms=int((time.monotonic() - started) * 1000),
                )
            if filled and user_message_id:
                try:
                    await self.repo.update_message_attachments(
                        user_message_id,
                        [
                            {
                                key: value
                                for key, value in item.items()
                                if key not in {"url", "expires_at"}
                            }
                            for item in attachments
                        ],
                    )
                except Exception as exc:  # noqa: BLE001 - persistence is best effort
                    logger.warning(
                        "[chat] persist vision evidence failed: {}", str(exc)[:200]
                    )
            return attachments
        except Exception as exc:  # noqa: BLE001 - vision must never break the turn
            logger.warning("[chat] vision stage failed: {}", str(exc)[:200])
            if trace is not None:
                trace("vision_stage_failed", error=str(exc)[:200])
            return attachments

    async def _ensure_pipeline_plugins(self, scenario: AgentScenario) -> None:
        bound_ids = await self.tool_service.list_bound_tool_ids(scenario.id)
        bound_slots = {
            plugin_type for tool_id in bound_ids if (plugin_type := MCP_TOOLS.get_plugin_type(tool_id))
        }
        missing = [slot for slot in PIPELINE_PLUGIN_SLOT_ORDER if slot not in bound_slots]
        if not missing:
            return
        names = "、".join(stage_display_title(slot) for slot in missing)
        raise ServiceError(
            f"场景「{scenario.name}」缺少管道插件：{names}。请到「场景装配 → 插件」补齐后再对话。",
            409,
        )

    async def _run_pipeline(
        self,
        agent: Agent,
        scenario: AgentScenario,
        chat_session: ChatSession,
        message: str,
        history: list[dict[str, str]],
        system_prompt: str,
        *,
        request_id: str = "",
        trace_id: str = "",
        end_user: EndUser | None = None,
        previous_evidence: dict[str, Any] | None = None,
        user_message_id: int | None = None,
        attachments: list[dict[str, Any]] | None = None,
        reasoning_level: str = "",
        vault_refs_block: str = "",
        run_pk: int = 0,
    ) -> ChatResult:
        started = time.monotonic()
        turn_factory = with_reasoning_override(self.model_factory, reasoning_level)
        emitted: list[ReplySegment] = []
        session_id = chat_session.id
        agent_id = agent.id
        scenario_id = scenario.id
        scenario_name = scenario.name
        display = display_enabled(scenario.extra)
        display_trace: dict[str, Any] = {
            "steps": [],
            "thinking": [],
            "suppressed": False,
            "suppressed_reason": "",
        }

        def emit_thinking(payload: dict[str, Any]) -> None:
            if payload.get("suppressed"):
                display_trace["suppressed"] = True
                display_trace["suppressed_reason"] = str(payload.get("reason") or "")
            elif len(display_trace["thinking"]) < 200:
                display_trace["thinking"].append(payload)
            self.emit_sync("thinking", payload)

        collector = ReasoningCollector(emit_thinking, enabled=display)

        def flush_reasoning() -> None:
            if not display:
                return
            try:
                if ctx.tool_display_used or ctx.previous_evidence or ctx.followup_context:
                    collector.suppress("tool_used")
                else:
                    collector.flush()
            except Exception as exc:  # noqa: BLE001 - display must never break the turn
                logger.warning("reasoning display failed: {}", str(exc)[:200])

        async def emit_segment(segment: ReplySegment) -> None:
            flush_reasoning()
            emitted.append(segment)
            await self.emit(
                "message",
                {
                    "session_id": chat_session.id,
                    "content": _display_text(segment.reply),
                    "segment_id": segment.segment_id,
                    "intent_type": segment.intent_type,
                    "action": segment.action,
                    "suggested_reply": segment.suggested_reply,
                },
            )

        async def emit_delta(delta: Any) -> None:
            flush_reasoning()
            await self.emit(
                "delta",
                {
                    "text": delta.text,
                    "segment_id": delta.segment_id,
                    "intent_type": delta.intent_type,
                    "index": delta.index,
                },
            )

        def stage_sink(entry: dict[str, Any]) -> None:
            # Synchronous queueing keeps ``step`` events ordered with the reply events
            # emitted from the finalizer instead of racing on the event loop.
            if not display:
                return
            if entry.get("running"):
                # Start announcements stream live but stay out of the persisted
                # display trace: history replays only completed steps.
                projected = project_step_running(entry)
                if projected is not None:
                    self.emit_sync("step", projected)
                return
            if marks_tool_execution(entry):
                ctx.tool_display_used = True
                collector.suppress("tool_used")
            projected = project_step(entry)
            if projected is not None:
                if len(display_trace["steps"]) < 200:
                    display_trace["steps"].append(projected)
                self.emit_sync("step", projected)

        app_rules = await self.app_service.enabled_rules(scenario.id)
        attached = list(attachments or [])
        resolved_finalizer = llm_registry.resolve(
            llm_registry.CALL_POINT_REPLY_FINALIZER, scenario.id
        )
        vision_enabled = bool(
            resolved_finalizer and resolved_finalizer.vision_supported
        )
        state_block = (
            render_state_block(parse_state(chat_session.state_json))
            if settings.state_enabled
            else ""
        )
        enterprise_info: dict[str, Any] = {}
        enterprise_role = ""
        enterprise_department = ""
        enterprise_contact_info: dict[str, Any] = {}
        enterprise_id_value = (chat_session.enterprise_id or "").strip()
        if enterprise_id_value and end_user is not None:
            from app.models.end_user import Enterprise

            enterprise_row = await self.session.get(Enterprise, enterprise_id_value)
            if enterprise_row is not None:
                enterprise_info = enterprise_public(enterprise_row)
                binding_row = await get_binding(
                    self.session, end_user.id, enterprise_row.id
                )
                if binding_row is not None:
                    enterprise_role = binding_row.role or ""
                    enterprise_department = binding_row.department or ""
                    enterprise_contact_info = dict(binding_row.contact_info or {})
        ctx = PipelineContext(
            scenario_id=scenario.id,
            agent_id=agent.id,
            session_id=chat_session.id,
            user_message=message,
            user_id=end_user.id if end_user else "",
            user_message_id=user_message_id,
            user_basic_info=dict(end_user.basic_info or {}) if end_user else {},
            user_profile=end_user.profile if end_user else "",
            enterprise=enterprise_info,
            enterprise_role=enterprise_role,
            enterprise_department=enterprise_department,
            enterprise_contact_info=enterprise_contact_info,
            state_block=state_block,
            history_messages=list(history),
            vault_refs_block=vault_refs_block,
            system_prompt=system_prompt,
            scene_name=scenario.name,
            session_metadata=dict(chat_session.extra or {}),
            trace_id=trace_id,
            reasoning_level=reasoning_level,
            app_rules=app_rules,
            terminal_mode=terminal_mode_of(scenario.extra),
            reply_format=reply_format_of(scenario.extra),
            previous_evidence=dict(previous_evidence or {}),
            attachments=attached,
            image_urls=[
                str(item["url"])
                for item in attached
                if item.get("kind") == "image" and item.get("url")
            ],
            vision_enabled=vision_enabled,
        )
        if any(item.get("kind") == "image" for item in attached) and not vision_enabled:
            ctx.trace("vision_skipped", reason="model_not_marked_vision")
        else:
            ctx.attachments = await self._enrich_vision(
                attached,
                enabled=vision_enabled,
                call_point=llm_registry.CALL_POINT_REPLY_FINALIZER,
                scenario_id=scenario.id,
                turn_factory=turn_factory,
                user_message=message,
                user_message_id=user_message_id,
                trace=ctx.trace,
            )
        ctx.emit_stream_segment = emit_segment
        ctx.emit_reply_segment = emit_segment
        ctx.emit_stream_delta = emit_delta
        ctx.stage_span_sink = stage_sink
        ctx.display_enabled = display
        if display and ctx.previous_evidence:
            collector.suppress("prior_evidence")

        executor = McpToolExecutor(
            self.session,
            model_factory=routing_factory(
                turn_factory, call_point="argument_builder", scenario_id=scenario.id
            ),
            actor_user_id=end_user.id if end_user else "",
            actor_session_id=chat_session.id,
            actor_api_key_id=chat_session.api_key_id or "",
            actor_agent_id=agent.id,
            actor_scenario_id=scenario.id,
            actor_message_id=user_message_id,
            actor_user_message=message,
        )
        pipeline = HarnessPipeline(
            scenario_tool_service=self.tool_service,
            mcp_tool_executor=executor,
            session_repository=self.repo,
            model_factory=turn_factory,
            scenario_id=scenario.id,
            checkpoint_sink=partial(append_checkpoint, run_pk) if run_pk else None,
        )
        sink_token = (
            install_reasoning_sink(
                lambda call_point, text: collector.add(call_point, text)
            )
            if display
            else None
        )
        completed = False
        try:
            outcome = await pipeline.run(ctx)
            completed = True
        finally:
            if sink_token is not None:
                reset_reasoning_sink(sink_token)
            if completed:
                flush_reasoning()
        if outcome is None:
            raise ServiceError(
                f"场景「{scenario_name}」缺少管道插件，无法进入六段管道。"
                "请到「场景装配 → 插件」补齐后再对话。",
                409,
            )

        terminal = outcome.terminal
        if terminal is not None:
            return await self._finish_terminal(
                ctx=ctx,
                outcome=outcome,
                scenario=scenario,
                chat_session=chat_session,
                end_user=end_user,
                request_id=request_id,
                trace_id=trace_id,
                started=started,
                user_message_id=user_message_id,
                display=display,
                display_trace=display_trace,
            )

        segments = list(emitted) if emitted else list(outcome.segments)
        if not segments:
            segments = [
                ReplySegment(
                    segment_id=f"seg-0-{uuid.uuid4().hex[:8]}",
                    intent_type="chat",
                    action=outcome.action,
                    reply=outcome.final_reply or FALLBACK_REPLY,
                    suggested_reply=outcome.suggested_reply,
                )
            ]
        segments = [
            replace(
                segment,
                reply=await vault_service.tokenize_text(
                    self.session,
                    segment.reply,
                    owner_id=end_user.id if end_user else None,
                    api_key_id=chat_session.api_key_id,
                    source_kind=vault_service.SOURCE_REPLY,
                ),
            )
            for segment in segments
        ]
        if not emitted:
            for segment in segments:
                await emit_segment(segment)

        message_ids: list[int] = []
        evidence = build_turn_evidence(ctx, outcome.tool_results)
        for index, segment in enumerate(segments):
            trace = {
                "pipeline": PIPELINE_NAME,
                "action": segment.action,
                "raw_response": outcome.raw_response,
                "intent_type": segment.intent_type,
                "segment_id": segment.segment_id,
                "suggested_reply": segment.suggested_reply,
            }
            if evidence:
                trace["evidence"] = evidence
            if index == 0:
                trace["request_id"] = request_id
                trace["trace_id"] = trace_id
                trace["route_trace"] = ctx.route_trace
                trace["runtime_metadata"] = outcome.runtime_metadata
                if display and (
                    display_trace["steps"]
                    or display_trace["thinking"]
                    or display_trace["suppressed"]
                ):
                    trace["display_trace"] = display_trace
            saved = await self.repo.append_message(
                session_id,
                "assistant",
                _display_text(segment.reply),
                trace=trace,
            )
            message_ids.append(saved.id)

        try:
            await TraceScoreService(self.session).record(
                ctx=ctx,
                outcome=outcome,
                duration_ms=int((time.monotonic() - started) * 1000),
                request_id=request_id,
                trace_id=trace_id,
                session_id=session_id,
                message_id=message_ids[0] if message_ids else None,
                agent_id=agent_id,
                scenario_id=scenario_id,
            )
        except Exception as exc:  # noqa: BLE001 - 评分不得影响回复
            logger.warning(
                "trace score failed: session_id={} err={}",
                session_id,
                str(exc)[:200],
            )
        return ChatResult(
            session_id=session_id,
            message_ids=message_ids,
            reply=_display_text(segments[0].reply),
            action=outcome.action,
            segments=[
                {
                    "segment_id": item.segment_id,
                    "intent_type": item.intent_type,
                    "action": item.action,
                    "reply": _display_text(item.reply),
                    "suggested_reply": item.suggested_reply,
                }
                for item in segments
            ],
            trace=ctx.route_trace,
            scenario_id=scenario.id,
            pipeline=PIPELINE_NAME,
        )

    async def _finish_terminal(
        self,
        *,
        ctx: PipelineContext,
        outcome: Any,
        scenario: AgentScenario,
        chat_session: ChatSession,
        end_user: EndUser | None,
        request_id: str,
        trace_id: str,
        started: float,
        user_message_id: int | None,
        display: bool,
        display_trace: dict[str, Any],
    ) -> ChatResult:
        """Persist a refuse / handoff terminal outcome without any reply text."""
        terminal = outcome.terminal
        terminal_content_type = (
            "terminal_refuse" if terminal.kind == "refuse" else "terminal_handoff"
        )
        terminal_action = (
            ACTION_REFUSE if terminal.kind == "refuse" else ACTION_HANDOFF
        )
        message_ids: list[int] = []
        terminal_dict = terminal_to_dict(terminal) or {}
        # Strip internal-only fields from anything exposed outside the case table.
        public_terminal = {
            "kind": terminal.kind,
            "code": terminal.code,
            "reason": terminal.reason,
            "created_at": terminal.created_at,
        }
        case = None
        if terminal.kind == "handoff":
            case = await HandoffCaseService(self.session).create_case(
                scenario_id=scenario.id,
                agent_id=scenario.agent_id,
                session_id=chat_session.id,
                user_id=end_user.id if end_user else "",
                api_key_id=chat_session.api_key_id or "",
                user_message_id=user_message_id,
                kind="handoff",
                code=terminal.code,
                reason=terminal.reason,
                suggested_reply=terminal.suggested_reply,
                suggested_actions=list(terminal.suggested_actions or []),
            )
            terminal_dict["ticket_id"] = case.case_public_id
            public_terminal["ticket_id"] = case.case_public_id
            public_terminal["status"] = case.status
        else:
            case = await HandoffCaseService(self.session).create_case(
                scenario_id=scenario.id,
                agent_id=scenario.agent_id,
                session_id=chat_session.id,
                user_id=end_user.id if end_user else "",
                api_key_id=chat_session.api_key_id or "",
                user_message_id=user_message_id,
                kind="refuse",
                code=terminal.code,
                reason=terminal.reason,
            )
        trace = {
            "pipeline": PIPELINE_NAME,
            "action": terminal_action,
            "raw_response": outcome.raw_response,
            "intent_type": "chat",
            "segment_id": f"seg-0-{ctx.segment_nonce}",
            "suggested_reply": "",
            "request_id": request_id,
            "trace_id": trace_id,
            "route_trace": ctx.route_trace,
            "runtime_metadata": outcome.runtime_metadata,
            "terminal": terminal_dict,
        }
        if display and (
            display_trace["steps"]
            or display_trace["thinking"]
            or display_trace["suppressed"]
        ):
            trace["display_trace"] = display_trace
        saved = await self.repo.append_message(
            chat_session.id,
            "assistant",
            "",
            content_type=terminal_content_type,
            trace=trace,
        )
        message_ids.append(saved.id)
        if case is not None and case.assistant_message_id is None:
            case.assistant_message_id = saved.id
            await self.session.flush()
        try:
            await TraceScoreService(self.session).record(
                ctx=ctx,
                outcome=outcome,
                duration_ms=int((time.monotonic() - started) * 1000),
                request_id=request_id,
                trace_id=trace_id,
                session_id=chat_session.id,
                message_id=message_ids[0],
                agent_id=scenario.agent_id,
                scenario_id=scenario.id,
            )
        except Exception as exc:  # noqa: BLE001 - 评分不得影响终止结果
            logger.warning(
                "trace score failed: session_id={} err={}",
                chat_session.id,
                str(exc)[:200],
            )
        return ChatResult(
            session_id=chat_session.id,
            message_ids=message_ids,
            reply="",
            action=terminal_action,
            segments=[],
            trace=ctx.route_trace,
            scenario_id=scenario.id,
            pipeline=PIPELINE_NAME,
            terminal=public_terminal,
        )

    async def _run_plain(
        self,
        agent: Agent,
        scenario: AgentScenario | None,
        chat_session: ChatSession,
        message: str,
        history: list[dict[str, str]],
        system_prompt: str,
        *,
        request_id: str = "",
        trace_id: str = "",
        attachments: list[dict[str, Any]] | None = None,
        reasoning_level: str = "",
        vault_refs_block: str = "",
        user_message_id: int | None = None,
        user_context: str = "",
    ) -> ChatResult:
        turn_factory = with_reasoning_override(self.model_factory, reasoning_level)
        specs: list[dict[str, Any]] = []
        if scenario is not None:
            for tool_id in await self.tool_service.list_bound_tool_ids(scenario.id):
                if MCP_TOOLS.get_plugin_type(tool_id):
                    continue
                definition = MCP_TOOLS.get_definition(tool_id)
                if definition is not None:
                    specs.append(definition.to_mcp_spec())

        attached = list(attachments or [])
        resolved_plain = llm_registry.resolve(
            llm_registry.CALL_POINT_PLAIN_AGENT, scenario.id if scenario else ""
        )
        vision_enabled = bool(resolved_plain and resolved_plain.vision_supported)
        if any(item.get("kind") == "image" for item in attached):
            attached = await self._enrich_vision(
                attached,
                enabled=vision_enabled,
                call_point=llm_registry.CALL_POINT_PLAIN_AGENT,
                scenario_id=scenario.id if scenario else "",
                turn_factory=turn_factory,
                user_message=message,
                user_message_id=user_message_id,
            )
        image_urls = [
            str(item["url"])
            for item in attached
            if item.get("kind") == "image" and item.get("url")
        ]
        vision_skipped = bool(image_urls) and not vision_enabled
        if vision_skipped:
            logger.warning(
                "[chat] plain agent model lacks vision; attachments sent as URL text only"
            )

        messages: list[Any] = [SystemMessage(content=system_prompt)]
        if user_context:
            messages.append(SystemMessage(content=user_context))
        if vault_refs_block:
            messages.append(SystemMessage(content=vault_refs_block))
        for item in history:
            if item["role"] == "user":
                messages.append(HumanMessage(content=item["content"]))
            else:
                messages.append(AIMessage(content=item["content"]))
        current_text = message
        if attached:
            block = attachments_service.as_prompt_block(attached)
            current_text = f"{message}\n\n{block}" if message else block
        content: Any = current_text
        if vision_enabled and image_urls:
            parts: list[dict[str, Any]] = [{"type": "text", "text": current_text}]
            for url in image_urls[: settings.chat_attachment_max_images]:
                parts.append({"type": "image_url", "image_url": {"url": url}})
            content = parts
        messages.append(HumanMessage(content=content))

        model_name = agent.model.strip() or None
        scenario_key = scenario.id if scenario else ""
        try:
            plain_factory = routing_factory(
                turn_factory, call_point="plain_agent", scenario_id=scenario_key
            )
            model = plain_factory(model=model_name, temperature=agent.temperature)
        except LLMNotConfigured:
            text = "当前未配置默认模型：请在后台「模型配置」中设置默认路由，或填写 OH_LLM_API_KEY。"
            return await self._save_plain(
                chat_session,
                text,
                tool_names=[],
                note="llm_not_configured",
                request_id=request_id,
                trace_id=trace_id,
            )

        tool_names: list[str] = []
        segment_id = f"seg-0-{uuid.uuid4().hex[:8]}"
        if not specs:
            chunks: list[str] = []
            async for chunk in model.astream(messages):
                piece = _content_to_text(getattr(chunk, "content", chunk))
                if not piece:
                    continue
                chunks.append(piece)
                await self.emit(
                    "delta",
                    {
                        "text": piece,
                        "segment_id": segment_id,
                        "intent_type": "chat",
                        "index": 0,
                    },
                )
            text = "".join(chunks).strip() or FALLBACK_REPLY
        else:
            tool_defs = [
                {
                    "type": "function",
                    "function": {
                        "name": str(spec.get("name") or ""),
                        "description": str(spec.get("description") or ""),
                        "parameters": spec.get("inputSchema") or {"type": "object", "properties": {}},
                    },
                }
                for spec in specs
            ]
            bound_model = model.bind_tools(tool_defs)
            executor = McpToolExecutor(
                self.session,
                model_factory=routing_factory(
                    turn_factory, call_point="argument_builder", scenario_id=scenario_key
                ),
                actor_user_id=chat_session.user_id or "",
                actor_session_id=chat_session.id,
            )
            response = await bound_model.ainvoke(messages)
            for _ in range(3):
                calls = getattr(response, "tool_calls", None) or []
                if not calls:
                    break
                messages.append(response)
                for call in calls:
                    name = str(call.get("name") or "")
                    tool_names.append(name)
                    arguments = call.get("args") if isinstance(call.get("args"), dict) else {}
                    result = await executor.execute_by_name(
                        name,
                        arguments,
                        scenario_id=scenario.id if scenario else "",
                    )
                    content = (
                        (result or {}).get("content")
                        or json.dumps(result or {}, ensure_ascii=False)
                    )
                    messages.append(
                        ToolMessage(
                            content=str(content),
                            tool_call_id=str(call.get("id") or name),
                            name=name,
                        )
                    )
                response = await bound_model.ainvoke(messages)
            text = _content_to_text(getattr(response, "content", response)).strip()
            if not text:
                final = await model.ainvoke(messages)
                text = _content_to_text(getattr(final, "content", final)).strip()
            text = text or FALLBACK_REPLY
            text = await vault_service.tokenize_text(
                self.session,
                text,
                owner_id=chat_session.user_id,
                api_key_id=chat_session.api_key_id,
                source_kind=vault_service.SOURCE_REPLY,
            )
            await self.emit(
                "delta",
                {
                    "text": text,
                    "segment_id": segment_id,
                    "intent_type": "chat",
                    "index": 0,
                },
            )

        return await self._save_plain(
            chat_session,
            text,
            tool_names=tool_names,
            request_id=request_id,
            trace_id=trace_id,
            segment_id=segment_id,
            vision_skipped=vision_skipped,
        )

    async def _save_plain(
        self,
        chat_session: ChatSession,
        text: str,
        *,
        tool_names: list[str],
        note: str = "",
        request_id: str = "",
        trace_id: str = "",
        segment_id: str = "",
        vision_skipped: bool = False,
    ) -> ChatResult:
        reply = (text or "").strip() or FALLBACK_REPLY
        try:
            reply = await vault_service.tokenize_text(
                self.session,
                reply,
                owner_id=chat_session.user_id,
                api_key_id=chat_session.api_key_id,
                source_kind=vault_service.SOURCE_REPLY,
            )
        except vault_service.VaultKeyMissing as exc:
            raise ServiceError("敏感信息加密未配置，无法保存回复", 503) from exc
        segment_id = segment_id or f"seg-0-{uuid.uuid4().hex[:8]}"
        trace: dict[str, Any] = {
            "pipeline": "plain_agent",
            "tool_names": list(tool_names),
            **({"note": note} if note else {}),
            **({"vision_skipped": True} if vision_skipped else {}),
        }
        if request_id:
            trace["request_id"] = request_id
        if trace_id:
            trace["trace_id"] = trace_id
        saved = await self.repo.append_message(
            chat_session.id,
            "assistant",
            reply,
            trace=trace,
        )
        await self.emit(
            "message",
            {
                "session_id": chat_session.id,
                "content": reply,
                "segment_id": segment_id,
                "intent_type": "chat",
                "action": "reply",
                "suggested_reply": "",
            },
        )
        return ChatResult(
            session_id=chat_session.id,
            message_ids=[saved.id],
            reply=reply,
            action="reply",
            segments=[
                {
                    "segment_id": segment_id,
                    "intent_type": "chat",
                    "action": "reply",
                    "reply": reply,
                    "suggested_reply": "",
                }
            ],
            trace=[{"stage": "plain_agent", "tool_names": list(tool_names)}],
            pipeline="plain_agent",
            scenario_id=chat_session.scenario_id or "",
        )
