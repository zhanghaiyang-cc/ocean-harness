"""ReAct contracts shared by the six-stage pipeline (plan / select / execute / review)."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

RouteAction = Literal["plan", "direct_reply", "cannot_complete", "refuse", "handoff"]
StepAction = Literal["call_tool", "task"]
ReplyMode = Literal["combined", "separate"]
StepStatus = Literal["pending", "ready", "ok", "failed", "skipped", "invalid"]
LoopStatus = Literal[
    "running",
    "ok",
    "partial",
    "stalled",
    "failed",
    "timeout",
    "replan_exhausted",
    "cannot_complete",
    "refused",
    "handoff",
]
Sufficiency = Literal["complete", "partial", "insufficient"]
TerminalKind = Literal["refuse", "handoff"]
TERMINAL_CODES = frozenset(
    {
        "out_of_scope",
        "policy_blocked",
        "unsafe_content",
        "needs_human",
        "low_confidence",
        "manual_requested",
    }
)
TERMINAL_DEFAULT_REASONS = {
    "out_of_scope": "该问题超出我能回答的范围，暂时无法回答。",
    "policy_blocked": "该问题涉及内容策略限制，我无法回答。",
    "unsafe_content": "该问题涉及不安全内容，我无法回答。",
    "needs_human": "该问题需要人工协助处理，已为您转交人工。",
    "low_confidence": "我无法确认该问题的答案，为避免误导已停止回答。",
    "manual_requested": "已按您的要求转交人工处理。",
}


class TerminalDecision(BaseModel):
    kind: TerminalKind
    code: str = ""
    reason: str = ""
    suggested_reply: str = ""
    suggested_actions: list[str] = Field(default_factory=list)
    ticket_id: str = ""
    created_at: str = ""

    @field_validator("code", mode="before")
    @classmethod
    def _normalize_code(cls, value: Any) -> str:
        text = str(value or "").strip().lower()
        return text if text in TERMINAL_CODES else ""

    @field_validator("suggested_actions", mode="before")
    @classmethod
    def _coerce_actions(cls, value: Any) -> list[str]:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, (list, tuple)):
            return []
        return [str(item).strip() for item in value if str(item).strip()][:10]


class PlanStep(BaseModel):
    step_id: str
    action: StepAction = "call_tool"
    tool_id: str = ""
    task: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    allow_batch: bool = False
    retry_of: str = ""
    reason: str = ""

    @model_validator(mode="before")
    @classmethod
    def _accept_description_as_task(cls, data: Any) -> Any:
        """Models often emit ``description`` for task steps; accept it as ``task``."""
        if isinstance(data, dict) and data.get("action") == "task":
            task = str(data.get("task") or "").strip()
            description = str(data.get("description") or "").strip()
            if not task and description:
                data = {**data, "task": description}
        return data


class CapabilityRequest(BaseModel):
    need: str
    # "skill" is still accepted on input (legacy model output) but normalized to
    # "any"; the skill candidate pool no longer exists.
    kind: Literal["tool", "skill", "any"] = "any"

    @model_validator(mode="before")
    @classmethod
    def _fold_skill_kind(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("kind") == "skill":
            return {**data, "kind": "any"}
        return data


class CapabilityAnswer(BaseModel):
    need: str
    found: bool = False
    tool_ids: list[str] = Field(default_factory=list)
    note: str = ""


class CandidateSelection(BaseModel):
    tools: list[dict[str, Any]] = Field(default_factory=list)
    exhaustive: bool = False
    reason: str = ""
    dropped_tools: int = 0


class ExecutionPlan(BaseModel):
    route_action: RouteAction = "plan"
    steps: list[PlanStep] = Field(default_factory=list)
    reply_strategy: str = ""
    # Planner-declared delivery shape: ``separate`` only for requests that hold
    # several independent questions, each answered by its own step. Support
    # steps of one question (search -> fetch) must stay ``combined``.
    reply_mode: ReplyMode = "combined"
    reason: str = ""
    capability_requests: list[CapabilityRequest] = Field(default_factory=list)
    cannot_complete_reason: str = ""
    terminal_code: str = ""
    # Planner sets this when the current phase's results are required to decide
    # the next steps; the orchestrator then runs an internal checkpoint instead
    # of handing straight over to the reviewer.
    needs_continuation: bool = False
    # Written by the orchestrator; the planner never fills this in.
    phase: int = 1

    @field_validator("reply_mode", mode="before")
    @classmethod
    def _normalize_reply_mode(cls, value: Any) -> str:
        text = str(value or "").strip().lower()
        return "separate" if text in {"separate", "split", "multi", "multiple"} else "combined"


class PhaseDecision(BaseModel):
    next: Literal["continue", "done", "cannot_complete", "refuse", "handoff"] = "done"
    summary: str = ""
    next_focus: str = ""
    reason: str = ""
    cannot_complete_reason: str = ""
    terminal_code: str = ""


class SelectedStep(BaseModel):
    step_id: str
    action: StepAction
    tool_id: str = ""
    task: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    allow_batch: bool = False
    retry_of: str = ""
    reason: str = ""
    status: StepStatus = "ready"
    error_code: str = ""
    error: str = ""
    parallel_safe: bool = False
    phase: int = 1
    wave: int = 0


class StepResult(BaseModel):
    step_id: str
    action: StepAction
    tool_id: str = ""
    status: StepStatus = "ok"
    fingerprint: str = ""
    retry_count: int = 0
    reused: bool = False
    duration_ms: int = 0
    output: str = ""
    structured_output: dict[str, Any] = Field(default_factory=dict)
    error_code: str = ""
    error: str = ""
    round: int = 0
    usable: bool = True
    result_mode: str = ""
    phase: int = 1
    wave: int = 0


class ReviewIssue(BaseModel):
    step_id: str = ""
    code: str
    severity: Literal["blocking", "warning"] = "blocking"
    detail: str = ""
    replan_hint: str = ""


class ReviewVerdict(BaseModel):
    passed: bool = True
    sufficiency: Sufficiency = "complete"
    caveats: list[str] = Field(default_factory=list)
    replan_worthwhile: bool = True
    issues: list[ReviewIssue] = Field(default_factory=list)
    missing_steps: list[str] = Field(default_factory=list)
    replan_hint: str = ""
    source: Literal["rules", "llm", "skipped", "degraded"] = "rules"
    scope: Literal["execution", "cannot_complete", "terminal"] = "execution"

    @field_validator("sufficiency", mode="before")
    @classmethod
    def _normalize_sufficiency(cls, value: Any) -> str:
        text = str(value or "").strip().lower()
        mapping = {
            "complete": "complete",
            "partial": "partial",
            "insufficient": "insufficient",
            "完整": "complete",
            "部分": "partial",
            "部分通过": "partial",
            "partial_pass": "partial",
            "partially": "partial",
            "不完整": "insufficient",
            "不足": "insufficient",
            "incomplete": "insufficient",
        }
        return mapping.get(text, "complete")

    @field_validator("caveats", mode="before")
    @classmethod
    def _coerce_caveats(cls, value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [str(item) for item in value]
        return []


class ReActState(BaseModel):
    plan: ExecutionPlan | None = None
    selected_steps: list[SelectedStep] = Field(default_factory=list)
    step_results: list[StepResult] = Field(default_factory=list)
    review_verdict: ReviewVerdict | None = None
    replan_count: int = 0
    last_review_signature: str = ""
    status: LoopStatus = "running"
    degraded: bool = False
    replan_history: list[dict[str, Any]] = Field(default_factory=list)
    retry_counters: dict[str, int] = Field(default_factory=dict)  # 原始 step_id -> 已重试次数
    tool_mismatch_counts: dict[str, int] = Field(default_factory=dict)  # tool_id -> 连续答非所问轮数
    selection: CandidateSelection | None = None
    capability_answers: list[CapabilityAnswer] = Field(default_factory=list)
    candidate_rounds: int = 0
    cannot_complete_confirmed: bool = False
    phase: int = 1
    phase_plans: list[ExecutionPlan] = Field(default_factory=list)
    phase_summary: str = ""
    phase_history: list[dict[str, Any]] = Field(default_factory=list)
    checkpoint_degraded: bool = False
    terminal: TerminalDecision | None = None


def phase_prefix(phase: int) -> str:
    return "" if int(phase) <= 1 else f"p{int(phase)}_"


def namespace_plan(plan: ExecutionPlan, *, phase: int) -> ExecutionPlan:
    """Give phase>=2 steps globally unique ids; phase 1 stays byte-for-byte stable."""
    prefix = phase_prefix(phase)
    if not prefix:
        return plan.model_copy(update={"phase": max(1, int(phase))})
    local_ids = {step.step_id for step in plan.steps}

    def rename(value: str) -> str:
        return f"{prefix}{value}" if value in local_ids else value

    steps = [
        step.model_copy(
            update={
                "step_id": rename(step.step_id),
                "depends_on": [rename(dep) for dep in step.depends_on],
                "retry_of": rename(step.retry_of) if step.retry_of else "",
            }
        )
        for step in plan.steps
    ]
    return plan.model_copy(update={"steps": steps, "phase": int(phase)})


def step_fingerprint(tool_id: str, arguments: dict[str, Any] | None) -> str:
    payload = json.dumps(
        {"tool_id": tool_id, "arguments": arguments or {}},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()