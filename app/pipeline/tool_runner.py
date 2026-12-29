"""④ Tool runner: bounded execution of the primary intent (and safe read batches)."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from loguru import logger

from app.core.config import settings
from app.core.errors import (
    is_deterministic_protocol_error,
    is_network_error,
    is_non_retryable_tool_error,
)
from app.mcp.models import ORIGIN_A2A_AGENT
from app.pipeline.context import (
    MAX_ROUTER_INTENTS,
    IntentItem,
    PipelineContext,
    clip_json,
    clip_text,
    execution_context_block,
)
from app.pipeline.prior_context import build_prior_context
from app.pipeline.react_types import StepResult
from app.pipeline.tool_catalog import ToolCatalog, spec_name
from app.services.attachments import vision_evidence

ARGUMENT_GENERATION_RETRY = 1
HISTORY_LIMIT = 10

_PLACEHOLDER_PATTERN = re.compile(r"\{\{[^{}]+\}\}")


def _unresolved_placeholders(arguments: dict[str, Any]) -> list[str]:
    """Field paths still holding {{...}} references; such calls must not reach the tool."""
    found: list[str] = []

    def walk(value: Any, path: str) -> None:
        if isinstance(value, str):
            if _PLACEHOLDER_PATTERN.search(value):
                found.append(path)
        elif isinstance(value, dict):
            for key, item in value.items():
                walk(item, f"{path}.{key}" if path else str(key))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, f"{path}[{index}]")

    walk(arguments, "")
    return found


def _declared_properties(spec: dict[str, Any]) -> set[str]:
    schema = spec.get("inputSchema")
    if not isinstance(schema, dict):
        return set()
    properties = schema.get("properties")
    return set(properties) if isinstance(properties, dict) else set()


def _is_cross_scenario(spec: dict[str, Any]) -> bool:
    annotations = spec.get("annotations")
    return isinstance(annotations, dict) and bool(annotations.get("crossScenario"))


def _is_a2a_spec(spec: dict[str, Any]) -> bool:
    annotations = spec.get("annotations")
    return isinstance(annotations, dict) and annotations.get("origin") == ORIGIN_A2A_AGENT


def _structured_error_code(result: dict[str, Any]) -> str:
    structured = result.get("structured_content")
    if isinstance(structured, dict):
        return str(structured.get("code") or "").strip()
    return ""


def _depends_on_task(intent: IntentItem, prior_results: list[StepResult] | None) -> bool:
    """A step fed by a task result needs the builder to fold that text in."""
    depends_on = set(intent.depends_on or [])
    if not depends_on:
        return False
    return any(
        result.step_id in depends_on and result.action == "task"
        for result in prior_results or []
    )


class ToolRunner:
    def __init__(self, mcp_tool_executor: Any, catalog: ToolCatalog) -> None:
        self.mcp_tool_executor = mcp_tool_executor
        self.catalog = catalog

    async def run(
        self,
        ctx: PipelineContext,
        intents: list[IntentItem],
        candidates: list[dict[str, Any]],
    ) -> tuple[list[IntentItem], list[dict[str, Any]]]:
        if not intents:
            ctx.trace("tool_runner", executed=None, skipped="", dropped_intents=[])
            return [], []

        primary = intents[0]
        if primary.route_action != "call_tool":
            ctx.trace(
                "tool_runner",
                executed=None,
                skipped=primary.intent_type,
                dropped_intents=[item.intent_type for item in intents[1:]],
            )
            return [], []

        call_tool_intents = [item for item in intents if item.route_action == "call_tool"]
        allow_batch = all(item.allow_batch for item in call_tool_intents)

        if not allow_batch or len(call_tool_intents) == 1:
            spec = self.catalog.pick(ctx, primary, candidates)
            if spec is None:
                ctx.trace(
                    "tool_runner",
                    executed=None,
                    no_tool=True,
                    dropped_intents=[item.intent_type for item in call_tool_intents[1:]],
                )
                return [], []
            ctx.trace_start("tool_runner", tool=spec_name(spec))
            started = time.monotonic()
            result = await self._run_with_executor(ctx, spec, primary)
            self._stamp_intent(result, primary, 0)
            ctx.trace(
                "tool_runner",
                executed=spec_name(spec),
                intent_type=primary.intent_type,
                status=result.get("status"),
                reason=result.get("reason"),
                duration_ms=int((time.monotonic() - started) * 1000),
                arguments=clip_json(result.get("arguments") or {}),
                output=clip_text(result.get("content") or "", settings.trace_output_max_chars),
                structured_output=clip_json(result.get("structured_content") or {}, settings.trace_output_max_chars),
                dropped_intents=[item.intent_type for item in call_tool_intents[1:]],
                batch_mode=False,
            )
            return [primary], [result]

        return await self._run_batch(ctx, call_tool_intents, candidates)

    async def _run_batch(
        self,
        ctx: PipelineContext,
        call_tool_intents: list[IntentItem],
        candidates: list[dict[str, Any]],
    ) -> tuple[list[IntentItem], list[dict[str, Any]]]:
        executed: list[IntentItem] = []
        results: list[dict[str, Any]] = []
        dropped: list[str] = []
        started = time.monotonic()

        for intent in call_tool_intents[:MAX_ROUTER_INTENTS]:
            spec = self.catalog.pick(ctx, intent, candidates)
            if spec is None:
                dropped.append(intent.intent_type)
                continue
            result = await self._execute_with_retry(ctx, spec, intent)
            self._stamp_intent(result, intent, len(executed))
            executed.append(intent)
            results.append(result)

            structured = result.get("structured_content") or {}
            if isinstance(structured, dict) and structured.get("status") == "input_required":
                ctx.trace("tool_runner_batch_short_circuit", reason="input_required", tool=spec_name(spec))
                break

        dropped.extend(item.intent_type for item in call_tool_intents[MAX_ROUTER_INTENTS:])
        ctx.trace(
            "tool_runner",
            executed=[str(item.get("tool_name") or "") for item in results],
            intent_types=[item.intent_type for item in executed],
            status=[item.get("status") for item in results],
            duration_ms=int((time.monotonic() - started) * 1000),
            dropped_intents=dropped,
            batch_mode=True,
        )
        return executed, results

    @staticmethod
    def _stamp_intent(result: dict[str, Any], intent: IntentItem, index: int) -> None:
        if isinstance(result, dict):
            result["intent_type"] = intent.intent_type
            result["intent_index"] = int(index)

    @staticmethod
    def _placeholder_failure(
        ctx: PipelineContext,
        spec: dict[str, Any],
        arguments: dict[str, Any],
        fields: list[str],
    ) -> dict[str, Any]:
        tool_name = spec_name(spec)
        ctx.trace(
            "tool_runner_placeholder_blocked",
            tool=tool_name,
            fields=fields[:5],
        )
        return {
            "tool_name": tool_name,
            "description": str(spec.get("description") or ""),
            "status": "failed",
            "usable": False,
            "result_mode": "reference",
            "arguments": dict(arguments or {}),
            "content": "",
            "structured_content": {},
            "reason": f"argument_placeholder_unresolved:{','.join(fields[:5])}",
        }

    async def prepare_step_arguments(
        self,
        ctx: PipelineContext,
        spec: dict[str, Any],
        intent: IntentItem,
        *,
        prior_results: list[StepResult] | None = None,
    ) -> dict[str, Any]:
        selected = {
            "tool_name": spec_name(spec),
            "reason": intent.reason or intent.intent_type,
            "preset_arguments": dict(intent.params or {}),
        }
        prior_context = self._prior_context(ctx, intent, prior_results)
        return await self._prepare_arguments_with_retry(
            ctx,
            spec,
            selected,
            prior_context=prior_context,
            force_builder=_depends_on_task(intent, prior_results),
        )

    async def execute_step(
        self,
        ctx: PipelineContext,
        spec: dict[str, Any],
        intent: IntentItem,
        *,
        arguments: dict[str, Any] | None = None,
        prior_results: list[StepResult] | None = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        result = await self._execute_with_retry(
            ctx,
            spec,
            intent,
            first_arguments=arguments,
            prior_context=self._prior_context(ctx, intent, prior_results),
        )
        result["duration_ms"] = int((time.monotonic() - started) * 1000)
        result.setdefault("retry_count", 0)
        return result

    @staticmethod
    def _prior_context(
        ctx: PipelineContext,
        intent: IntentItem,
        prior_results: list[StepResult] | None,
    ) -> str:
        return build_prior_context(
            prior_results,
            current_step_id=intent.intent_type,
            depends_on=intent.depends_on,
            summary=ctx.react_state.phase_summary,
        )

    async def _execute_with_retry(
        self,
        ctx: PipelineContext,
        spec: dict[str, Any],
        intent: IntentItem,
        *,
        first_arguments: dict[str, Any] | None = None,
        prior_context: str = "",
    ) -> dict[str, Any]:
        tool_name = spec_name(spec)
        if _is_a2a_spec(spec):
            if first_arguments is not None:
                result = await self._execute_with_arguments(ctx, spec, first_arguments, intent)
            else:
                result = await self._run_with_executor(
                    ctx, spec, intent, prior_context=prior_context
                )
            result["retry_count"] = 0
            return result
        last_result: dict[str, Any] = {}
        last_arguments: dict[str, Any] = {}
        last_backoff = 0.0
        retry_limit = max(0, int(settings.react_tool_execution_retry))

        for attempt in range(retry_limit + 1):
            if attempt == 0:
                if first_arguments is not None:
                    result = await self._execute_with_arguments(
                        ctx, spec, first_arguments, intent
                    )
                else:
                    result = await self._run_with_executor(
                        ctx, spec, intent, prior_context=prior_context
                    )
            else:
                error_reason = str(last_result.get("error_reason") or "")
                if self._is_network_error(error_reason) and not (
                    is_deterministic_protocol_error(error_reason)
                ):
                    ctx.trace(
                        "tool_runner_retry",
                        tool=tool_name,
                        attempt=attempt,
                        strategy="same_arguments",
                        backoff_seconds=round(last_backoff, 3),
                        error_reason=clip_text(error_reason, 200),
                    )
                    result = await self._execute_with_arguments(ctx, spec, last_arguments, intent)
                else:
                    ctx.trace(
                        "tool_runner_retry",
                        tool=tool_name,
                        attempt=attempt,
                        strategy="regenerate_arguments",
                        backoff_seconds=round(last_backoff, 3),
                        error_reason=clip_text(error_reason, 200),
                    )
                    result = await self._run_with_executor(
                        ctx, spec, intent, error_reason=error_reason, prior_context=prior_context
                    )

            result["retry_count"] = attempt
            last_result = result
            last_arguments = dict(result.get("arguments") or {})
            if result.get("status") == "success":
                return result

            error_reason = str(result.get("error_reason") or "")
            if not error_reason:
                return result
            error_code = _structured_error_code(result)
            if attempt >= retry_limit:
                ctx.trace(
                    "tool_runner_retry_exhausted",
                    tool=tool_name,
                    attempts=attempt + 1,
                    error_code=error_code,
                    last_error_reason=clip_text(error_reason, 200),
                )
                return result
            if is_non_retryable_tool_error(error_code, error_reason):
                ctx.trace(
                    "tool_runner_fast_fail",
                    tool=tool_name,
                    attempts=attempt + 1,
                    error_code=error_code,
                    error_reason=clip_text(error_reason, 200),
                )
                return result

            last_backoff = await self._wait_before_retry(attempt)
        return last_result

    @staticmethod
    async def _wait_before_retry(attempt: int) -> float:
        base = max(0.0, float(settings.react_tool_retry_backoff_seconds))
        if base <= 0:
            return 0.0
        cap = max(base, float(settings.react_tool_retry_backoff_max_seconds))
        delay = min(cap, base * (2**attempt))
        await asyncio.sleep(delay)
        return delay

    @staticmethod
    def _is_network_error(error_reason: str) -> bool:
        return is_network_error(error_reason)

    async def _execute_with_arguments(
        self,
        ctx: PipelineContext,
        spec: dict[str, Any],
        arguments: dict[str, Any],
        intent: IntentItem,
    ) -> dict[str, Any]:
        prepared = dict(arguments or {})
        declared = _declared_properties(spec)
        if ctx.session_id and not _is_cross_scenario(spec) and "session_id" in declared:
            prepared["session_id"] = ctx.session_id
        if ctx.scene_name and "scene_name" in declared:
            prepared["scene_name"] = ctx.scene_name
        unresolved = _unresolved_placeholders(prepared)
        if unresolved:
            return self._placeholder_failure(ctx, spec, prepared, unresolved)
        return await self.mcp_tool_executor.execute_with_arguments(
            spec,
            prepared,
            selected_tool={
                "tool_name": spec_name(spec),
                "reason": intent.reason or intent.intent_type,
                "preset_arguments": dict(intent.params or {}),
            },
            scenario_id=ctx.scenario_id,
        )

    async def _run_with_executor(
        self,
        ctx: PipelineContext,
        spec: dict[str, Any],
        intent: IntentItem,
        *,
        error_reason: str = "",
        prior_context: str = "",
    ) -> dict[str, Any]:
        return await self._call_shared_tool(
            ctx,
            spec,
            selected_tool={
                "tool_name": spec_name(spec),
                "reason": intent.reason or intent.intent_type,
                "preset_arguments": dict(intent.params or {}),
            },
            error_reason=error_reason,
            prior_context=prior_context,
        )

    async def _call_shared_tool(
        self,
        ctx: PipelineContext,
        spec: dict[str, Any],
        *,
        selected_tool: dict[str, Any],
        error_reason: str = "",
        prior_context: str = "",
    ) -> dict[str, Any]:
        tool_name = spec_name(spec)
        try:
            arguments = await self._prepare_arguments_with_retry(
                ctx,
                spec,
                selected_tool,
                error_reason=error_reason,
                prior_context=prior_context,
            )
        except Exception as exc:  # noqa: BLE001 - return a neutral failed result, finalizer decides
            logger.warning(
                "pipeline: argument generation failed: tool={}, scenario_id={}, error={}",
                tool_name,
                ctx.scenario_id,
                exc,
            )
            ctx.trace(
                "tool_runner_argument_failed",
                tool=tool_name,
                error=str(exc)[:200],
                user_message=clip_text(ctx.user_message, 200),
            )
            return {
                "tool_name": tool_name,
                "description": str(spec.get("description") or ""),
                "status": "failed",
                "usable": False,
                "result_mode": "reference",
                "arguments": {},
                "content": "",
                "structured_content": {},
                "reason": f"argument_generation_failed:{str(exc)[:200]}",
            }

        declared = _declared_properties(spec)
        if ctx.session_id and not _is_cross_scenario(spec) and "session_id" in declared:
            arguments["session_id"] = ctx.session_id
        if ctx.scene_name and "scene_name" in declared:
            arguments["scene_name"] = ctx.scene_name
        unresolved = _unresolved_placeholders(arguments)
        if unresolved:
            return self._placeholder_failure(ctx, spec, arguments, unresolved)
        return await self.mcp_tool_executor.execute_with_arguments(
            spec,
            arguments,
            selected_tool=selected_tool,
            scenario_id=ctx.scenario_id,
        )

    async def _prepare_arguments_with_retry(
        self,
        ctx: PipelineContext,
        spec: dict[str, Any],
        selected_tool: dict[str, Any],
        *,
        error_reason: str = "",
        prior_context: str = "",
        force_builder: bool = False,
    ) -> dict[str, Any]:
        last_error: Exception | None = None
        attempt_error = error_reason
        for attempt in range(ARGUMENT_GENERATION_RETRY + 1):
            try:
                return await self.mcp_tool_executor.prepare_arguments(
                    spec,
                    user_message=ctx.user_message or "",
                    history_messages=list(ctx.history_messages or [])[-HISTORY_LIMIT:],
                    vision_evidence=vision_evidence(ctx.attachments),
                    selected_tool=selected_tool,
                    system_prompt=ctx.system_prompt or "",
                    scenario_id=ctx.scenario_id,
                    retry_error_reason=attempt_error if attempt > 0 or attempt_error else "",
                    preset_arguments=dict(selected_tool.get("preset_arguments") or {}),
                    prior_context=prior_context,
                    time_context=ctx.time_context,
                    force_builder=force_builder,
                    user_context=execution_context_block(ctx),
                )
            except Exception as exc:  # noqa: BLE001 - retried once, then surfaced
                last_error = exc
                attempt_error = str(exc)
                logger.warning(
                    "pipeline: argument generation attempt failed: tool={}, error={}",
                    spec_name(spec),
                    exc,
                )
        raise RuntimeError(f"argument generation failed: {last_error}") from last_error
