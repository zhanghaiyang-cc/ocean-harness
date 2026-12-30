"""Six-stage ReAct orchestrator.

    load catalog + resolve plugin slots
      -> reject when the scenario has no pipeline plugin bound
      -> ① gatekeeper (plugin, short-circuit or pass-through)
      -> ② candidate selector (built-in, exhaustive by default)
      -> loop: ③ planner -> plan resolver -> ④ react executor -> ⑤ reviewer
      -> ⑥ reply finalizer (plugin)
      -> persist pending input once at the single exit

②③④⑤ are fixed built-in stages; only ① and ⑥ dispatch to scenario plugins.
ChatService rejects a scenario missing either swappable slot before entering;
``None`` only signals a misconfigured admission and is surfaced as an error.
Any pipeline exception is converted into a plain apologetic reply so the
caller never receives an empty reply.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from datetime import datetime
from typing import Any

from loguru import logger

from app.core.config import settings
from app.core.llm import get_chat_model, routing_factory
from app.mcp.registry import MCP_TOOLS
from app.pipeline.candidate_selector import CandidateSelector
from app.pipeline.context import (
    ACTION_HANDOFF,
    ACTION_REFUSE,
    ACTION_REPLY,
    PENDING_MODE_SUPPLEMENT,
    RAW_GATE,
    RAW_TERMINAL,
    GateDecision,
    IntentItem,
    PipelineContext,
    PipelineOutcome,
    build_finalizer_arguments,
    build_gate_arguments,
    clip_text,
    execution_context_block,
    gate_decision_from_dict,
    outcome_from_dict,
    persist_pipeline_pending_state,
    terminal_to_dict,
)
from app.pipeline.checkpoint import (
    KIND_CHECKPOINT_DECIDED,
    KIND_PHASE_SWITCHED,
    KIND_REPLANNED,
    KIND_STEP_MERGED,
    KIND_TERMINAL,
    build_checkpoint_state,
)
from app.pipeline.default_finalizer import DefaultReplyFinalizer
from app.pipeline.default_planner import DefaultPlanner
from app.pipeline.evidence import resolve_followup
from app.pipeline.phase_checkpoint import PhaseCheckpoint
from app.pipeline.react_executor import ReactExecutor
from app.pipeline.react_reviewer import ReactReviewer
from app.pipeline.react_types import (
    TERMINAL_CODES,
    CandidateSelection,
    CapabilityAnswer,
    ExecutionPlan,
    PhaseDecision,
    PlanStep,
    ReActState,
    ReviewIssue,
    ReviewVerdict,
    SelectedStep,
    StepResult,
    TerminalDecision,
    namespace_plan,
    phase_prefix,
)
from app.pipeline.step_selector import StepSelector
from app.pipeline.terminal_judge import TerminalJudge, terminal_routes_for_mode
from app.pipeline.tool_catalog import (
    SLOT_KEY_GATEKEEPER,
    SLOT_KEY_REPLY_FINALIZER,
    SLOT_KEYS,
    ToolCatalog,
)
from app.pipeline.tool_runner import ToolRunner
from app.services import memory_tasks
from app.services.user_memory import UserMemoryExtractor

PIPELINE_NAME = "ocean_pipeline_v2"

STAGE_TO_SLOT: dict[str, str] = {
    "gatekeeper": "gatekeeper",
    "reply_finalizer": "reply_finalizer",
}

RESUME_STEP_ID = "s1"


def _merge_results(prior: list[StepResult], new: list[StepResult]) -> list[StepResult]:
    """按 step_id 合并，最新一轮结果为准。

    重规划会重新从 s1 编号，同 id 在新轮次代表新步骤；若沿用“历史成功
    结果优先”，本轮失败会被上一轮同名成功顶掉，旧结果就会被当成本轮产物
    继续投递。最终计划未复用的历史成功结果仍保留在列表中供收口参考。
    """
    merged: dict[str, StepResult] = {r.step_id: r for r in prior}
    for r in new:
        merged[r.step_id] = r
    return list(merged.values())


def _merge_capability(
    selection: CandidateSelection,
    answers: list[CapabilityAnswer],
    pool_tools: list[dict[str, Any]],
) -> CandidateSelection:
    tool_by_name = {str(spec.get("name") or ""): spec for spec in pool_tools}
    tools = {str(spec.get("name") or ""): spec for spec in selection.tools}
    for answer in answers or []:
        for tool_id in answer.tool_ids:
            if tool_id in tool_by_name:
                tools.setdefault(tool_id, tool_by_name[tool_id])
    return selection.model_copy(update={"tools": list(tools.values())})


def _load_json_value(text: str) -> Any | None:
    candidates = [text]
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except (TypeError, ValueError):
            continue
    return None


def _is_search_payload(data: Any) -> bool:
    if isinstance(data, dict) and isinstance(data.get("results"), list) and "query" in data:
        return True
    if isinstance(data, list) and data:
        sample = [item for item in data[:3] if isinstance(item, dict)]
        return bool(sample) and all(
            "url" in item and "content" not in item for item in sample
        )
    return False


def _search_urls(data: Any) -> list[str]:
    items = data.get("results") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    return [
        str(item.get("url") or "").strip()
        for item in items
        if isinstance(item, dict) and str(item.get("url") or "").strip()
    ]


def _review_signature(results: list[StepResult]) -> str:
    """Fingerprint the evidence, not the reviewer's wording, to detect a stall.

    Search queries rephrase easily; their result URLs are the stable evidence.
    Page payloads (crawl/fetch output) are hashed in full, so a new page or a
    changed page breaks the signature while a rephrased query does not.
    """

    page_hashes: set[str] = set()
    reasoning_hashes: set[str] = set()
    urls: set[str] = set()
    for result in results:
        text = str(result.output or "")
        data = _load_json_value(text)
        if data is not None and _is_search_payload(data):
            urls.update(url.lower() for url in _search_urls(data))
            continue
        if not text:
            continue
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
        if result.action == "task":
            reasoning_hashes.add(digest)
        else:
            page_hashes.add(digest)
    # A task step usually reasons over the fetched page. When page evidence
    # exists, ignore its rephrasing so the same page is not fetched forever.
    hashes = page_hashes or reasoning_hashes
    tools = "|".join(
        sorted({f"{result.tool_id}:{result.status}" for result in results})
    )
    return f"{tools}::{'|'.join(sorted(hashes))}::{','.join(sorted(urls)[:30])}"


def _failure_reason(item: StepResult) -> str:
    text = (item.error or "").strip() or (item.output or "").strip()
    return clip_text(text, 160) if text else item.error_code


def _final_scope(state: ReActState) -> list[StepResult]:
    """收口与审查共用的结果集：最终计划的结果 + 未被取代的历史成功结果。

    重规划会重新从 s1 编号；``_merge_results`` 已保证同一 step_id 只保留
    最新一轮结果，因此计划里的 step_id 不会命中旧轮次残留的同名结果。
    计划之外的历史成功结果仍保留，供收口器综合，但不作为独立步骤投递。
    """
    plan = state.plan or ExecutionPlan()
    by_id = {result.step_id: result for result in state.step_results}
    scope: list[StepResult] = []
    seen: set[str] = set()
    for step in plan.steps:
        result = by_id.get(step.step_id)
        if result is None:
            continue
        scope.append(result)
        seen.add(result.step_id)
    superseded = {step.retry_of for step in plan.steps if step.retry_of}
    for result in state.step_results:
        if result.step_id in seen or result.step_id in superseded:
            continue
        if result.status == "ok" and result.usable:
            scope.append(result)
            seen.add(result.step_id)
    return scope


MISMATCH_ISSUE_CODES = frozenset({"answer_mismatch", "wrong_tool"})


def _issue_tool_id(used: dict[str, str], step_id: str) -> str:
    if not step_id:
        tool_ids = set(used.values())
        return next(iter(tool_ids)) if len(tool_ids) == 1 else ""
    if step_id in used:
        return used[step_id]
    tail = step_id.split(":")[-1]
    for sid, tool_id in used.items():
        if sid.split(":")[-1] == tail:
            return tool_id
    return ""


def _track_tool_mismatch(
    ctx: PipelineContext, plan: ExecutionPlan, verdict: ReviewVerdict
) -> dict[str, int]:
    """Count consecutive answer_mismatch rounds per tool for the replanner."""
    counts = ctx.react_state.tool_mismatch_counts
    used = {
        step.step_id: step.tool_id
        for step in plan.steps
        if step.action == "call_tool" and step.tool_id
    }
    if not used:
        return counts
    flagged: set[str] = set()
    for issue in verdict.issues:
        if issue.severity != "blocking" or issue.code not in MISMATCH_ISSUE_CODES:
            continue
        tool_id = _issue_tool_id(used, issue.step_id)
        if tool_id:
            flagged.add(tool_id)
    for tool_id in set(used.values()):
        counts[tool_id] = counts.get(tool_id, 0) + 1 if tool_id in flagged else 0
    return counts


class HarnessPipeline:
    def __init__(
        self,
        *,
        scenario_tool_service: Any,
        mcp_tool_executor: Any,
        session_repository: Any,
        model_factory: Any = get_chat_model,
        stage_models: dict[str, Any] | None = None,
        scenario_id: str = "",
        memory_extractor: Any | None = None,
        checkpoint_sink: Any = None,
    ) -> None:
        self.catalog = ToolCatalog(scenario_tool_service)
        self.runner = ToolRunner(mcp_tool_executor, self.catalog)
        self.session_repository = session_repository
        self.model_factory = model_factory
        self.mcp_tool_executor = mcp_tool_executor
        self.stage_models = dict(stage_models or {})
        self.scenario_id = scenario_id or ""
        self.memory_extractor = memory_extractor or UserMemoryExtractor(
            model_factory=self.model_factory
        )
        self.checkpoint_sink = checkpoint_sink
        self._slot_plugins: dict[str, str] = {}
        self.default_planner = DefaultPlanner(
            self._dynamic_factory("planner"),
            self._dynamic_factory("planner_replan"),
        )
        self.phase_checkpoint = PhaseCheckpoint(
            self._dynamic_factory("planner_checkpoint")
        )
        self.candidate_selector = CandidateSelector()
        self.selector = StepSelector()
        self.executor = ReactExecutor(self.runner, self._dynamic_factory("react_task"))
        self.default_reviewer = ReactReviewer(self._dynamic_factory("reviewer"))
        self.default_finalizer = DefaultReplyFinalizer(self._dynamic_factory("reply_finalizer"))
        self.terminal_judge = TerminalJudge(self._dynamic_factory("terminal_judge"))

    def _dynamic_factory(self, stage: str) -> Any:
        """Resolve the current slot plugin at call time (slots are known after catalog.load)."""

        def factory(**kwargs: Any) -> Any:
            return self.model_for(stage)(**kwargs)

        return factory

    def model_for(self, stage: str) -> Any:
        override = self.stage_models.get(stage)
        if isinstance(override, dict) and override.get("model"):
            model_name = str(override["model"])
            return routing_factory(
                lambda **kwargs: self.model_factory(model=model_name, **kwargs),
                call_point=stage,
                scenario_id=self.scenario_id,
            )
        slot = STAGE_TO_SLOT.get(stage, "")
        plugin_id = self._slot_plugins.get(slot, "") if slot else ""
        return routing_factory(
            self.model_factory,
            call_point=stage,
            scenario_id=self.scenario_id,
            plugin_id=plugin_id,
        )

    async def run(self, ctx: PipelineContext) -> PipelineOutcome | None:
        started = time.monotonic()
        ctx.reset_clock(started)
        try:
            outcome = await self._execute(ctx)
        except Exception as exc:  # noqa: BLE001 - pipeline failures degrade to a plain reply
            logger.warning(
                "pipeline failed: scenario_id={}, session_id={}, error={}",
                ctx.scenario_id,
                ctx.session_id,
                exc,
            )
            ctx.trace("pipeline_failed", error=str(exc)[:200])
            outcome = PipelineOutcome(
                action=ACTION_REPLY,
                final_reply="抱歉，系统处理出现异常，请稍后再试。",
                raw_response=RAW_GATE,
                runtime_metadata={"rule": "pipeline_exception", "reason": str(exc)[:200]},
            )
        if outcome is None:
            return None
        await self._snapshot(ctx, KIND_TERMINAL)
        if ctx.execution_mode != "scheduled_task":
            await persist_pipeline_pending_state(self.session_repository, ctx, outcome)
        return outcome

    async def _snapshot(self, ctx: PipelineContext, kind: str) -> None:
        if self.checkpoint_sink is None:
            return
        # Build the payload synchronously before awaiting the sink so a background
        # memory task cannot mutate state mid-serialization.
        state = build_checkpoint_state(ctx)
        try:
            await self.checkpoint_sink(kind, state)
        except Exception as exc:  # noqa: BLE001 - snapshots must never break the pipeline
            logger.warning(
                "pipeline checkpoint snapshot failed: kind={}, error={}",
                kind,
                str(exc)[:200],
            )

    async def _execute(self, ctx: PipelineContext) -> PipelineOutcome | None:
        execution_user_context = execution_context_block(ctx)
        ctx.trace(
            "pipeline_start",
            pipeline=PIPELINE_NAME,
            scenario_id=ctx.scenario_id,
            user_message=clip_text(ctx.user_message, 200),
            history_count=len(ctx.history_messages or []),
            profile_chars=len(ctx.user_profile or ""),
            execution_user_context_chars=len(execution_user_context),
            now=ctx.time_context.now.isoformat(),
            timezone=ctx.time_context.tz,
        )

        candidates = await self.catalog.load(ctx)
        self._slot_plugins = dict(ctx.pipeline_slots)
        slots = ctx.pipeline_slots
        missing_slots = [key for key in SLOT_KEYS if key not in slots]

        if not slots:
            ctx.trace(
                "pipeline_entry",
                admitted=False,
                missing_slots=[],
                loaded_slots=[],
                hint="bind one plugin each for gatekeeper and reply_finalizer",
            )
            logger.info(
                "pipeline entry rejected (no plugin bound): scenario_id={}, candidate_count={}",
                ctx.scenario_id,
                len(candidates),
            )
            return None

        ctx.trace(
            "pipeline_entry",
            admitted=True,
            missing_slots=missing_slots,
            loaded_slots=sorted(slots),
            reasoning_level=ctx.reasoning_level,
        )

        gate = await self._run_gate(ctx, slots)
        if ctx.execution_mode != "scheduled_task":
            self._spawn_memory(ctx)
        if gate.hit and gate.outcome is not None:
            ctx.trace("pipeline_short_circuit", gate=gate.rule, pending_mode=gate.pending_mode)
            return gate.outcome

        resumed_pending = gate.hit and gate.pending_mode == PENDING_MODE_SUPPLEMENT
        ctx.max_replans = max(0, min(int(settings.react_max_replans), 5))
        loop_started = time.monotonic()
        try:
            await asyncio.wait_for(
                self._react_loop(
                    ctx,
                    candidates,
                    resume_input=gate.resume_input if resumed_pending else None,
                ),
                timeout=settings.react_timeout_seconds,
            )
        except TimeoutError:
            ctx.react_state.status = "timeout"
            ctx.trace(
                "react_timeout",
                replan_count=ctx.react_state.replan_count,
                elapsed_ms=int((time.monotonic() - loop_started) * 1000),
            )

        if ctx.react_state.terminal is not None:
            if ctx.memory_task is not None:
                ctx.memory_task.cancel()
            return await self._finalize_terminal(ctx)

        return await self._finalize(ctx, candidates, slots, resumed_pending=resumed_pending)

    async def _react_loop(
        self,
        ctx: PipelineContext,
        candidates: list[dict[str, Any]],
        *,
        resume_input: dict[str, Any] | None = None,
    ) -> None:
        selection = await self._run_candidate_selector(ctx, candidates)
        ctx.react_state.selection = selection

        if not resume_input:
            followup = resolve_followup(
                ctx.history_messages, ctx.user_message, ctx.previous_evidence
            )
            if followup is not None:
                ctx.followup_reference = followup.reference
                ctx.followup_context = followup.to_dict()
                ctx.trace(
                    "followup_detected",
                    kind=followup.kind,
                    reference=clip_text(followup.reference, 200),
                    url=clip_text(followup.url, 300),
                    sources=len(followup.sources),
                    tool_calls=len(followup.tool_calls),
                    history_count=len(ctx.history_messages or []),
                )

        if resume_input:
            plan = ExecutionPlan(
                route_action="plan",
                steps=[
                    PlanStep(
                        step_id=RESUME_STEP_ID,
                        tool_id=str(resume_input.get("tool_id") or ""),
                        reason="gate_resume",
                    )
                ],
                reason="gate_resume",
            )
            ctx.trace(
                "planner",
                source="gate_resume",
                plan=plan.model_dump(),
                user_message=clip_text(ctx.user_message, 500),
                replan_round=0,
            )
        else:
            plan = await self._run_planner(
                ctx, selection, replan_round=0, allow_followup_retry=True
            )
            if plan is None:
                ctx.react_state.status = "replan_exhausted"
                return
            selection, plan = await self._resolve_capability(ctx, selection, plan, candidates)
            ctx.react_state.selection = selection
            if plan is None:
                ctx.react_state.status = "replan_exhausted"
                return
        plan = namespace_plan(plan, phase=1)
        ctx.react_state.phase = 1
        ctx.react_state.phase_plans = [plan]
        ctx.react_state.plan = plan
        max_phases = max(1, min(int(settings.react_max_phases), 5))
        allow_checkpoint = True

        while True:
            if ctx.react_state.plan is None:
                ctx.react_state.status = "replan_exhausted"
                return
            plan = ctx.react_state.plan
            if plan.route_action in {"refuse", "handoff"}:
                if self._enter_terminal(ctx, plan):
                    return
                continue
            if plan.route_action == "cannot_complete":
                replanned = await self._review_cannot_complete(ctx, selection, plan)
                if replanned is None:
                    # None means either the conclusion is settled (status already
                    # cannot_complete) or the replan call failed; settle the latter.
                    if ctx.react_state.status != "cannot_complete":
                        ctx.react_state.status = "replan_exhausted"
                    return
                replanned = namespace_plan(replanned, phase=ctx.react_state.phase)
                ctx.react_state.plan = replanned
                if ctx.react_state.phase_plans:
                    ctx.react_state.phase_plans[-1] = replanned
                allow_checkpoint = False
                await self._snapshot(ctx, KIND_REPLANNED)
                continue
            if plan.route_action != "plan":
                ctx.react_state.status = "ok"
                return
            selected = await self._run_selector(ctx, plan, selection)
            ctx.react_state.selected_steps = selected
            results = await self.executor.execute(
                ctx,
                selected,
                selection.tools,
                ctx.react_state.step_results,
                phase=ctx.react_state.phase,
            )
            ctx.react_state.step_results = _merge_results(ctx.react_state.step_results, results)
            await self._snapshot(ctx, KIND_STEP_MERGED)

            decision = await self._maybe_checkpoint(
                ctx, plan, results, selection, max_phases, allow_checkpoint
            )
            if decision is not None and decision.next == "cannot_complete":
                ctx.react_state.plan = ExecutionPlan(
                    route_action="cannot_complete",
                    steps=[],
                    cannot_complete_reason=decision.cannot_complete_reason,
                    reason=decision.reason or "checkpoint_cannot_complete",
                    phase=ctx.react_state.phase,
                )
                await self._snapshot(ctx, KIND_CHECKPOINT_DECIDED)
                continue
            if decision is not None and decision.next in {"refuse", "handoff"}:
                ctx.react_state.plan = ExecutionPlan(
                    route_action=decision.next,
                    steps=[],
                    terminal_code=decision.terminal_code,
                    reason=decision.reason or "checkpoint_terminal",
                    phase=ctx.react_state.phase,
                )
                await self._snapshot(ctx, KIND_CHECKPOINT_DECIDED)
                continue
            if decision is not None and decision.next == "continue":
                next_plan = await self._run_phase_planner(ctx, selection, decision)
                if next_plan is not None and next_plan.route_action == "cannot_complete":
                    ctx.react_state.plan = namespace_plan(
                        next_plan, phase=ctx.react_state.phase
                    )
                    await self._snapshot(ctx, KIND_CHECKPOINT_DECIDED)
                    continue
                if next_plan is not None and next_plan.route_action in {"refuse", "handoff"}:
                    ctx.react_state.plan = namespace_plan(
                        next_plan, phase=ctx.react_state.phase
                    )
                    await self._snapshot(ctx, KIND_CHECKPOINT_DECIDED)
                    continue
                if next_plan is not None and next_plan.route_action == "plan" and next_plan.steps:
                    ctx.react_state.phase += 1
                    ctx.react_state.phase_summary = decision.summary
                    ctx.react_state.phase_history.append(
                        {
                            "phase": ctx.react_state.phase,
                            "summary": clip_text(decision.summary, 500),
                            "next_focus": clip_text(decision.next_focus, 300),
                            "reason": clip_text(decision.reason, 200),
                        }
                    )
                    next_plan = namespace_plan(
                        next_plan, phase=ctx.react_state.phase
                    )
                    ctx.react_state.phase_plans.append(next_plan)
                    ctx.react_state.plan = next_plan
                    ctx.react_state.last_review_signature = ""
                    allow_checkpoint = True
                    ctx.trace(
                        "planner_phase",
                        phase=ctx.react_state.phase,
                        source="built_in",
                        plan=next_plan.model_dump(),
                    )
                    await self._snapshot(ctx, KIND_PHASE_SWITCHED)
                    continue
                ctx.react_state.checkpoint_degraded = True
                ctx.react_state.degraded = True
                ctx.trace(
                    "planner_checkpoint",
                    phase=ctx.react_state.phase,
                    next="degraded",
                    reason="continue_plan_failed" if next_plan is None else "continue_plan_empty",
                )
                await self._snapshot(ctx, KIND_CHECKPOINT_DECIDED)

            signature = _review_signature(_final_scope(ctx.react_state))
            verdict = await self._run_reviewer(
                ctx, plan, selected, _final_scope(ctx.react_state)
            )
            ctx.react_state.review_verdict = verdict
            if verdict.passed:
                ctx.react_state.status = (
                    "partial" if verdict.sufficiency == "partial" else "ok"
                )
                return
            _track_tool_mismatch(ctx, plan, verdict)
            if not verdict.replan_worthwhile:
                ctx.react_state.status = "stalled"
                ctx.trace(
                    "react_stalled",
                    reason="review_replan_not_worthwhile",
                    sufficiency=verdict.sufficiency,
                    caveats=list(verdict.caveats),
                )
                return
            if signature and signature == ctx.react_state.last_review_signature:
                ctx.react_state.status = "stalled"
                ctx.trace(
                    "react_stalled",
                    reason="no_new_evidence",
                    signature=signature[:300],
                    caveats=list(verdict.caveats),
                )
                return
            ctx.react_state.last_review_signature = signature
            if ctx.react_state.replan_count >= ctx.max_replans:
                ctx.react_state.status = "replan_exhausted"
                return
            ctx.react_state.replan_count += 1
            summary = {
                "round": ctx.react_state.replan_count,
                "issue_codes": [issue.code for issue in verdict.issues],
                "replan_hint": verdict.replan_hint,
            }
            ctx.react_state.replan_history.append(summary)
            ctx.trace(
                "react_replan",
                round=summary["round"],
                issue_codes=summary["issue_codes"],
                replan_hint=summary["replan_hint"],
            )
            new_plan = await self._run_planner(
                ctx,
                selection,
                replan_round=ctx.react_state.replan_count,
                prior_results=ctx.react_state.step_results,
                review_issues=verdict.issues,
            )
            if new_plan is None:
                ctx.react_state.status = "replan_exhausted"
                return
            new_plan = namespace_plan(new_plan, phase=ctx.react_state.phase)
            ctx.react_state.plan = new_plan
            if ctx.react_state.phase_plans:
                ctx.react_state.phase_plans[-1] = new_plan
            allow_checkpoint = False
            await self._snapshot(ctx, KIND_REPLANNED)

    async def _maybe_checkpoint(
        self,
        ctx: PipelineContext,
        plan: ExecutionPlan,
        results: list[StepResult],
        selection: CandidateSelection,
        max_phases: int,
        allow: bool,
    ) -> PhaseDecision | None:
        state = ctx.react_state
        if not allow or not plan.needs_continuation:
            return None

        skip_reason = ""
        planned_steps = max(
            len({step.step_id for item in state.phase_plans for step in item.steps}),
            len({result.step_id for result in state.step_results}),
        )
        if max_phases <= 1:
            skip_reason = "disabled"
        elif state.phase >= max_phases:
            skip_reason = "max_phases"
        elif any(
            result.status != "ok" or not result.usable for result in results
        ):
            skip_reason = "step_failed"
        elif (
            float(settings.react_timeout_seconds) - ctx.elapsed_seconds()
            < float(settings.react_phase_min_remaining_seconds)
        ):
            skip_reason = "budget"
        elif planned_steps >= int(settings.react_max_steps_total):
            skip_reason = "steps_total"
        if skip_reason:
            ctx.trace(
                "planner_checkpoint",
                phase=state.phase,
                next="done",
                reason=skip_reason,
            )
            return None

        decision = await self.phase_checkpoint.decide(
            ctx,
            phase=state.phase,
            max_phases=max_phases,
            plan=plan,
            results=results,
            summary=state.phase_summary,
            selection=selection,
            replans_left=max(0, ctx.max_replans - state.replan_count),
        )
        if decision is None:
            state.checkpoint_degraded = True
            state.degraded = True
            ctx.trace(
                "planner_checkpoint",
                phase=state.phase,
                next="degraded",
                reason="llm_failed",
            )
            return None
        ctx.trace(
            "planner_checkpoint",
            phase=state.phase,
            next=decision.next,
            summary=clip_text(decision.summary, 800),
            next_focus=clip_text(decision.next_focus, 300),
            reason=clip_text(decision.reason, 200),
        )
        return decision

    async def _run_phase_planner(
        self,
        ctx: PipelineContext,
        selection: CandidateSelection,
        decision: PhaseDecision,
    ) -> ExecutionPlan | None:
        next_phase = ctx.react_state.phase + 1
        return await self.default_planner.continue_phase(
            ctx,
            selection,
            phase=next_phase,
            summary=decision.summary,
            prior_results=ctx.react_state.step_results,
            decision=decision,
        )

    async def _run_candidate_selector(
        self,
        ctx: PipelineContext,
        candidates: list[dict[str, Any]],
    ) -> CandidateSelection:
        try:
            return await self.candidate_selector.select(ctx, candidates)
        except Exception as exc:  # noqa: BLE001 - selector failure degrades to full catalog
            logger.warning("candidate selector failed, degrading to full catalog: {}", exc)
            fallback = CandidateSelection(
                tools=list(candidates),
                exhaustive=True,
                reason="selector_failed",
            )
            ctx.trace(
                "candidate_selector",
                exhaustive=True,
                reason="selector_failed",
                tool_ids=[str(spec.get("name") or "") for spec in fallback.tools],
                dropped_tools=0,
            )
            return fallback

    async def _resolve_capability(
        self,
        ctx: PipelineContext,
        selection: CandidateSelection,
        plan: ExecutionPlan | None,
        candidates: list[dict[str, Any]],
    ) -> tuple[CandidateSelection, ExecutionPlan | None]:
        if plan is None or not plan.capability_requests:
            return selection, plan
        if selection.exhaustive:
            ctx.trace(
                "candidate_requests_ignored",
                needs=[item.need for item in plan.capability_requests],
                reason="exhaustive_catalog",
            )
            return selection, plan.model_copy(update={"capability_requests": []})
        max_rounds = max(0, min(int(settings.react_max_candidate_rounds), 5))
        while plan.capability_requests:
            if ctx.react_state.candidate_rounds >= max_rounds:
                needs = [item.need for item in plan.capability_requests]
                if plan.steps:
                    ctx.trace(
                        "candidate_requests_exhausted", needs=needs, kept_steps=len(plan.steps)
                    )
                    return selection, plan.model_copy(update={"capability_requests": []})
                ctx.trace("candidate_requests_exhausted", needs=needs, forced="cannot_complete")
                return selection, plan.model_copy(
                    update={
                        "capability_requests": [],
                        "route_action": "cannot_complete",
                        "cannot_complete_reason": plan.cannot_complete_reason
                        or "能力确认轮次用尽，仍缺必要工具或技能",
                    }
                )
            ctx.react_state.candidate_rounds += 1
            answers = await self.candidate_selector.answer(
                ctx,
                selection,
                plan.capability_requests,
                pool_tools=candidates,
            )
            ctx.react_state.capability_answers.extend(answers)
            selection = _merge_capability(selection, answers, candidates)
            plan = await self.default_planner.plan(
                ctx,
                selection,
                capability_answers=list(ctx.react_state.capability_answers),
            )
            ctx.trace(
                "planner",
                source="capability_round",
                plan=plan.model_dump() if plan else None,
                capability_round=ctx.react_state.candidate_rounds,
                user_message=clip_text(ctx.user_message, 500),
            )
            if plan is None:
                return selection, None
        return selection, plan

    async def _review_cannot_complete(
        self,
        ctx: PipelineContext,
        selection: CandidateSelection,
        plan: ExecutionPlan,
    ) -> ExecutionPlan | None:
        verdict = await self.default_reviewer.review_cannot_complete(ctx, plan, selection)
        ctx.react_state.review_verdict = verdict
        ctx.trace(
            "reviewer",
            passed=verdict.passed,
            source=verdict.source,
            scope=verdict.scope,
            issues=[item.model_dump() for item in verdict.issues],
        )
        if verdict.passed or ctx.react_state.replan_count >= ctx.max_replans:
            ctx.react_state.cannot_complete_confirmed = verdict.passed
            ctx.react_state.status = "cannot_complete"
            # Do not clear react_state.plan: cannot_complete_reason drives the
            # finalizer and runtime_metadata; the loop ends via the None return.
            return None
        ctx.react_state.replan_count += 1
        ctx.react_state.replan_history.append(
            {
                "round": ctx.react_state.replan_count,
                "issue_codes": [item.code for item in verdict.issues],
                "replan_hint": verdict.replan_hint,
            }
        )
        ctx.trace(
            "react_replan",
            round=ctx.react_state.replan_count,
            issue_codes=[item.code for item in verdict.issues],
            replan_hint=verdict.replan_hint,
        )
        return await self._run_planner(
            ctx,
            selection,
            replan_round=ctx.react_state.replan_count,
            prior_results=ctx.react_state.step_results,
            review_issues=verdict.issues,
        )

    @staticmethod
    def _followup_autofetch_plan(
        selection: CandidateSelection, followup: dict[str, Any]
    ) -> ExecutionPlan | None:
        """Deterministic last resort: fetch the resolved follow-up URL read-only."""

        url = str((followup or {}).get("url") or "").strip()
        if not url:
            return None
        for spec in selection.tools or []:
            annotations = spec.get("annotations") or {}
            if annotations.get("readOnlyHint") is not True:
                continue
            schema = spec.get("inputSchema") or spec.get("input_schema") or {}
            if "url" not in (schema.get("properties") or {}):
                continue
            tool_id = str(spec.get("name") or "")
            if not tool_id:
                continue
            return ExecutionPlan(
                route_action="plan",
                needs_continuation=False,
                steps=[
                    PlanStep(
                        step_id="s1",
                        action="call_tool",
                        tool_id=tool_id,
                        params={"url": url},
                        reason="followup_autofetch",
                    )
                ],
                reason="followup_autofetch",
            )
        return None

    async def _run_planner(
        self,
        ctx: PipelineContext,
        selection: CandidateSelection,
        *,
        replan_round: int,
        prior_results: list[StepResult] | None = None,
        review_issues: Any = None,
        allow_followup_retry: bool = False,
    ) -> ExecutionPlan | None:
        stage = "planner" if replan_round <= 0 else "planner_replan"
        ctx.trace_start(stage, replan_round=int(replan_round))
        source = "built_in"
        trace_extra: dict[str, Any] = {
            "user_message": clip_text(ctx.user_message, 500),
            "replan_round": int(replan_round),
        }
        if review_issues:
            trace_extra["issues"] = [issue.model_dump() for issue in review_issues]
        replan_verdict = ctx.react_state.review_verdict
        if replan_round > 0 and replan_verdict is not None and replan_verdict.replan_hint:
            trace_extra["replan_hint"] = clip_text(replan_verdict.replan_hint, 300)
        if replan_round <= 0:
            plan = await self.default_planner.plan(
                ctx,
                selection,
                capability_answers=list(ctx.react_state.capability_answers),
            )
            if (
                allow_followup_retry
                and (ctx.followup_reference or ctx.followup_context)
                and plan is not None
                and plan.route_action in {"direct_reply", "cannot_complete"}
            ):
                first_route = plan.route_action
                first_reason = clip_text(plan.reason, 200)
                retry = await self.default_planner.plan(
                    ctx,
                    selection,
                    capability_answers=list(ctx.react_state.capability_answers),
                    force_followup=True,
                )
                if retry is not None:
                    plan = retry
                    source = "followup_retry"
                ctx.trace(
                    "planner_followup_retry",
                    first_route=first_route,
                    first_reason=first_reason,
                    retry_route=retry.route_action if retry else "",
                    retry_reason=clip_text(retry.reason, 200) if retry else "",
                )
                if plan is not None and plan.route_action in {"direct_reply", "cannot_complete"}:
                    auto = self._followup_autofetch_plan(selection, ctx.followup_context)
                    if auto is not None:
                        plan = auto
                        source = "followup_autofetch"
                        ctx.trace(
                            "planner_followup_autofetch",
                            tool_id=auto.steps[0].tool_id,
                            url=clip_text(auto.steps[0].params.get("url"), 300),
                        )
        else:
            verdict = ctx.react_state.review_verdict or ReviewVerdict(
                passed=False, issues=list(review_issues or []), source="rules"
            )
            phase = int(ctx.react_state.phase)
            verdict = verdict.model_copy(
                update={"issues": self._localize_issues(verdict.issues, phase)}
            )
            plan = await self.default_planner.replan(
                ctx,
                ctx.react_state.plan or ExecutionPlan(),
                self._localize_results(list(prior_results or []), phase),
                verdict,
                selection,
            )
        ctx.trace(
            stage,
            source=source,
            plan=plan.model_dump() if plan else None,
            **trace_extra,
        )
        return plan

    @staticmethod
    def _localize_results(
        results: list[StepResult], phase: int
    ) -> list[StepResult]:
        prefix = phase_prefix(phase)
        if not prefix:
            return results
        return [
            item.model_copy(update={"step_id": item.step_id[len(prefix) :]})
            if item.step_id.startswith(prefix)
            else item
            for item in results
        ]

    @staticmethod
    def _localize_issues(issues: list[Any], phase: int) -> list[Any]:
        prefix = phase_prefix(phase)
        if not prefix:
            return list(issues)
        localized: list[Any] = []
        for issue in issues:
            if isinstance(issue, ReviewIssue) and issue.step_id.startswith(prefix):
                localized.append(
                    issue.model_copy(update={"step_id": issue.step_id[len(prefix) :]})
                )
            else:
                localized.append(issue)
        return localized

    async def _run_selector(
        self,
        ctx: PipelineContext,
        plan: ExecutionPlan,
        selection: CandidateSelection,
    ) -> list[SelectedStep]:
        prior_ids = {result.step_id for result in ctx.react_state.step_results}
        return await self.selector.select(
            ctx, plan, selection.tools, prior_ids=prior_ids
        )

    async def _run_reviewer(
        self,
        ctx: PipelineContext,
        plan: ExecutionPlan,
        selected: list[SelectedStep],
        results: list[StepResult],
    ) -> ReviewVerdict:
        ctx.trace_start("reviewer")
        return await self.default_reviewer.review(ctx, plan, selected, results)

    def _enter_terminal(self, ctx: PipelineContext, plan: ExecutionPlan) -> bool:
        kind = plan.route_action
        code = (plan.terminal_code or "").strip().lower()
        allowed = terminal_routes_for_mode(ctx.terminal_mode)
        if kind not in allowed or code not in TERMINAL_CODES:
            ctx.react_state.plan = plan.model_copy(
                update={
                    "route_action": "direct_reply",
                    "reason": "planner_invalid_terminal",
                    "steps": [],
                    "capability_requests": [],
                    "terminal_code": "",
                }
            )
            ctx.trace("terminal_rejected", kind=kind, code=code, mode=ctx.terminal_mode)
            return False
        terminal = TerminalDecision(
            kind=kind,
            code=code,
            reason="",
            created_at=datetime.utcnow().isoformat(timespec="seconds") + "Z",
        )
        ctx.react_state.terminal = terminal
        ctx.react_state.status = "refused" if kind == "refuse" else "handoff"
        ctx.trace(
            "terminal_decision",
            kind=kind,
            code=code,
            mode=ctx.terminal_mode,
            replan_count=ctx.react_state.replan_count,
        )
        return True

    async def _finalize_terminal(self, ctx: PipelineContext) -> PipelineOutcome:
        terminal = ctx.react_state.terminal
        if terminal is None:
            terminal = TerminalDecision(
                kind="refuse",
                code="out_of_scope",
                created_at=datetime.utcnow().isoformat(timespec="seconds") + "Z",
            )
        terminal = await self.terminal_judge.generate(ctx, terminal, ctx.react_state.step_results)
        terminal = self.terminal_judge.with_fallback(terminal)
        ctx.react_state.terminal = terminal
        ctx.trace(
            "terminal_decided",
            kind=terminal.kind,
            code=terminal.code,
            reason=clip_text(terminal.reason, 200),
        )
        action = ACTION_REFUSE if terminal.kind == "refuse" else ACTION_HANDOFF
        return PipelineOutcome(
            action=action,
            final_reply="",
            raw_response=RAW_TERMINAL,
            runtime_metadata={"rule": "terminal", "react": self._react_metadata(ctx)},
            segments=[],
            terminal=terminal,
        )

    async def _finalize(
        self,
        ctx: PipelineContext,
        candidates: list[dict[str, Any]],
        slots: dict[str, str],
        *,
        resumed_pending: bool,
    ) -> PipelineOutcome:
        if ctx.react_state.terminal is not None:
            return await self._finalize_terminal(ctx)
        await self._trace_memory(ctx)
        ctx.trace_start("reply_finalizer_plugin")
        intents, tool_results, executed_intents = self._map_results(ctx)
        self._collect_tool_images(ctx, tool_results)
        finalizer_id = slots.get(SLOT_KEY_REPLY_FINALIZER, "")
        if finalizer_id:
            outcome = await self._call_plugin(
                ctx,
                finalizer_id,
                build_finalizer_arguments(
                    ctx,
                    intents,
                    tool_results,
                    candidates,
                    self,
                    resumed_pending=resumed_pending,
                    executed_intents=executed_intents,
                ),
                stage="reply_finalizer_plugin",
                parse=outcome_from_dict,
                default=lambda _raw: PipelineOutcome(
                    action=ACTION_REPLY,
                    final_reply="抱歉，回复生成失败，请稍后再试。",
                    raw_response=RAW_GATE,
                    runtime_metadata={"rule": "pipeline_exception", "reason": "finalizer_plugin_empty"},
                ),
            )
        else:
            outcome = await self.default_finalizer.finalize(
                ctx,
                intents,
                tool_results,
                executed_intents=executed_intents,
            )
        if outcome is not None:
            outcome.runtime_metadata = {
                **outcome.runtime_metadata,
                "react": self._react_metadata(ctx),
            }
        return outcome

    @staticmethod
    def _collect_tool_images(
        ctx: PipelineContext, tool_results: list[dict[str, Any]]
    ) -> None:
        """Feed KB image hits into the existing vision channel.

        User attachments keep priority; tool images are appended up to the same
        cap so a vision-capable reply model can read what the tool retrieved.
        """

        if not ctx.vision_enabled:
            return
        limit = max(0, int(settings.chat_attachment_max_images))
        images = [str(url) for url in ctx.image_urls if str(url)]
        seen = set(images)
        for result in tool_results:
            structured = result.get("structured_output")
            if not isinstance(structured, dict):
                continue
            for value in structured.get("image_urls") or []:
                url = str(value or "")
                if not url.startswith(("http://", "https://", "data:")):
                    continue
                if url in seen:
                    continue
                if len(images) >= limit:
                    break
                images.append(url)
                seen.add(url)
            if len(images) >= limit:
                break
        ctx.image_urls = images[:limit]

    @staticmethod
    def _map_results(
        ctx: PipelineContext,
    ) -> tuple[list[IntentItem], list[dict[str, Any]], list[IntentItem]]:
        state = ctx.react_state
        plan = state.plan or ExecutionPlan()
        if plan.route_action in {"refuse", "handoff"} or state.terminal is not None:
            return [], [], []
        if plan.route_action == "direct_reply":
            return [
                IntentItem(intent_type="chat", route_action="direct_reply", reason=plan.reason)
            ], [], []
        if plan.route_action == "cannot_complete":
            return [
                IntentItem(
                    intent_type="chat",
                    route_action="cannot_complete",
                    direct_reply=plan.cannot_complete_reason,
                    reason=plan.reason,
                )
            ], [], []
        separate_reply = any(
            item.reply_mode == "separate"
            for item in (state.phase_plans or [plan])
        )
        selected = {step.step_id: step for step in state.selected_steps}
        intents: list[IntentItem] = []
        results: list[dict[str, Any]] = []

        def append(item: StepResult) -> None:
            step = selected.get(item.step_id)
            intents.append(
                IntentItem(
                    intent_type=item.step_id,
                    tool_id=item.tool_id,
                    route_action="call_tool",
                    allow_batch=bool(step.allow_batch) if step else False,
                    separate_reply=separate_reply,
                )
            )
            results.append(
                {
                    "step_id": item.step_id,
                    "status": "success" if item.status == "ok" and item.usable else "error",
                    "content": item.output,
                    "structured_output": dict(item.structured_output or {}),
                    "tool_name": item.tool_id,
                    "reason": item.error_code if item.status == "ok" else _failure_reason(item),
                    "usable": item.usable,
                    "result_mode": item.result_mode,
                    "round": item.round,
                    "phase": item.phase,
                    "wave": item.wave,
                    "action": item.action,
                }
            )

        scope = _final_scope(state)
        for item in scope:
            append(item)
        # 失败步骤不能进 _final_scope（审查器会据 step_failed 反复 replan），
        # 但收口器必须知道失败事实，否则会拿仅存的成功结果编造任务已完成。
        seen = {item.step_id for item in scope}
        superseded = {step.retry_of for step in plan.steps if step.retry_of}
        for item in state.step_results:
            if item.step_id in seen or item.step_id in superseded:
                continue
            if item.status == "ok" and item.usable:
                continue
            append(item)
        return intents, results, intents

    @staticmethod
    def _react_metadata(ctx: PipelineContext) -> dict[str, Any]:
        state = ctx.react_state
        plan = state.plan
        selection = state.selection
        plan_steps = (
            {step.step_id for item in state.phase_plans for step in item.steps}
            if state.phase_plans
            else ({step.step_id for step in plan.steps} if plan else set())
        )
        step_total = max(
            len(plan_steps),
            len({result.step_id for result in state.step_results}),
        )
        return {
            "status": state.status,
            "plan": plan.model_dump() if plan else None,
            "selected_steps": [step.model_dump() for step in state.selected_steps],
            "step_results": [result.model_dump() for result in state.step_results],
            "review_verdict": state.review_verdict.model_dump() if state.review_verdict else None,
            "replan_count": state.replan_count,
            "replan_history": list(state.replan_history),
            "degraded": state.degraded,
            "phase": state.phase,
            "phase_count": len(state.phase_plans),
            "phase_history": list(state.phase_history),
            "phase_summary": clip_text(state.phase_summary, 1000),
            "checkpoint_degraded": state.checkpoint_degraded,
            "step_total": step_total,
            "step_success": sum(1 for r in state.step_results if r.status == "ok"),
            "step_failed": sum(
                1 for r in state.step_results if r.status in {"failed", "invalid"}
            ),
            "retry_total": sum(int(r.retry_count or 0) for r in state.step_results),
            "candidate_selection": {
                "exhaustive": bool(selection.exhaustive) if selection else False,
                "tool_count": len(selection.tools) if selection else 0,
                "dropped_tools": int(selection.dropped_tools) if selection else 0,
                "reason": selection.reason if selection else "",
            },
            "candidate_rounds": int(state.candidate_rounds),
            "capability_answers": [item.model_dump() for item in state.capability_answers],
            "cannot_complete_reason": plan.cannot_complete_reason if plan else "",
            "cannot_complete_confirmed": bool(state.cannot_complete_confirmed),
            "terminal": terminal_to_dict(state.terminal),
        }

    def _spawn_memory(self, ctx: PipelineContext) -> None:
        if (
            not settings.memory_extraction_enabled
            or not ctx.user_id
            or not ctx.user_message_id
        ):
            return
        history_limit = max(0, int(settings.memory_extract_history_limit))
        history = (
            list(ctx.history_messages[-history_limit:]) if history_limit else []
        )
        ctx.memory_started_ms = int(ctx.elapsed_seconds() * 1000)
        ctx.memory_task = memory_tasks.spawn(
            self._run_memory(
                ctx,
                user_id=ctx.user_id,
                agent_id=ctx.agent_id,
                scenario_id=ctx.scenario_id,
                session_id=ctx.session_id,
                user_message_id=ctx.user_message_id,
                user_message=ctx.user_message,
                history=history,
                time_context=ctx.time_context,
            ),
            name=(
                f"memory-{ctx.session_id}-{ctx.user_message_id}-"
                f"{uuid.uuid4().hex[:6]}"
            ),
        )

    async def _run_memory(self, ctx: PipelineContext, **kwargs: Any) -> Any:
        try:
            return await self.memory_extractor.run(**kwargs)
        finally:
            ctx.memory_finished_ms = int(ctx.elapsed_seconds() * 1000)

    @staticmethod
    def _memory_span(ctx: PipelineContext) -> tuple[int, int]:
        end_ms = ctx.memory_finished_ms or int(ctx.elapsed_seconds() * 1000)
        return end_ms, max(0, end_ms - ctx.memory_started_ms)

    async def _trace_memory(self, ctx: PipelineContext) -> None:
        task = ctx.memory_task
        if task is None:
            return
        try:
            summary = await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
        except TimeoutError:
            end_ms, duration_ms = self._memory_span(ctx)
            ctx.trace(
                "memory_extraction",
                status="pending",
                elapsed_ms=end_ms,
                duration_ms=duration_ms,
            )
            return
        except Exception as exc:  # noqa: BLE001 - observability must never break the reply
            end_ms, duration_ms = self._memory_span(ctx)
            ctx.trace(
                "memory_extraction",
                status="failed",
                error=str(exc)[:200],
                elapsed_ms=end_ms,
                duration_ms=duration_ms,
            )
            return
        if not isinstance(summary, dict):
            summary = {"status": "ok"}
        end_ms, duration_ms = self._memory_span(ctx)
        ctx.trace(
            "memory_extraction",
            status=summary.get("status", "ok"),
            ops_count=int(summary.get("ops_count", 0) or 0),
            candidates=summary.get("candidates", []),
            applied=summary.get("applied", []),
            elapsed_ms=end_ms,
            duration_ms=duration_ms,
        )

    async def _run_gate(self, ctx: PipelineContext, slots: dict[str, str]) -> GateDecision:
        gatekeeper_id = slots.get(SLOT_KEY_GATEKEEPER, "")
        if not gatekeeper_id:
            ctx.trace("gatekeeper", hit=False, gate="", plugin="none")
            return GateDecision(hit=False)
        return await self._call_plugin(
            ctx,
            gatekeeper_id,
            build_gate_arguments(ctx, self),
            stage="gatekeeper_plugin",
            parse=gate_decision_from_dict,
            default=lambda _raw: GateDecision(hit=False),
        )

    async def _call_plugin(
        self,
        ctx: PipelineContext,
        tool_id: str,
        arguments: dict[str, Any],
        *,
        stage: str,
        parse: Any,
        default: Any,
    ) -> Any:
        envelope = await MCP_TOOLS.execute(tool_id, arguments)
        payload = envelope.get("structuredContent") if isinstance(envelope, dict) else None
        payload = payload if isinstance(payload, dict) else {}
        ok = bool(payload.get("ok", True)) if payload else False
        data = payload.get("result")
        error = str(payload.get("error") or "")
        if not ok or (isinstance(data, dict) and data.get("error")):
            error = error or str(data.get("error") if isinstance(data, dict) else "") or "plugin returned no result"
            ctx.trace(stage, status="plugin_error", plugin=tool_id, error=clip_text(error, 200))
            return default(None)
        ctx.trace(stage, status="ok", plugin=tool_id)
        return parse(data)