"""Sanitized projection of pipeline trace entries and model thinking.

Strict mode: the public/administrative display never carries tool arguments,
tool results, retrieval content, URLs, raw error text or model free-form
decision prose. Only structural fields and templated summaries are emitted.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from app.mcp.registry import MCP_TOOLS
from app.pipeline.stages import stage_display_title

MAX_THINKING_TOTAL_CHARS = 8000
MAX_THINKING_BLOCK_CHARS = 2000

ALLOWED_CALL_POINTS: frozenset[str] = frozenset(
    {
        "gatekeeper",
        "planner",
        "planner_replan",
        "planner_checkpoint",
        "argument_builder",
        "react_task",
        "reviewer",
        "reply_finalizer",
    }
)

_STAGE_TITLES: dict[str, str] = {
    "pipeline_entry": "管道装配",
    "pipeline_short_circuit": "前置规则短路",
    "pipeline_failed": "管道异常",
    "planner": "③ 计划器",
    "planner_phase": "③ 计划推进",
    "planner_checkpoint": "③ 计划检查点",
    "react_replan": "③ 重新规划",
    "tool_runner": "④ 工具执行",
    "tool_runner_retry": "④ 工具重试",
    "tool_runner_retry_exhausted": "④ 工具重试耗尽",
    "tool_runner_fast_fail": "④ 工具快速失败",
    "tool_runner_batch_short_circuit": "④ 工具短路",
    "tool_runner_argument_failed": "④ 参数生成失败",
    "tool_runner_placeholder_blocked": "④ 参数占位符拦截",
    "react_executor": "④ 步骤执行",
    "react_task": "④ 子任务执行",
    "a2a": "④ 远程 Agent",
    "a2a_thinking": "④ 远程思考",
    "reviewer": "⑤ 审查器",
    "review_timeout": "⑤ 审查超时",
    "react_stalled": "⑤ 审查停滞",
    "react_timeout": "执行超时",
    "reply_finalizer": "⑥ 回复收口",
    "reply_finalizer_plugin": "⑥ 回复收口",
    "reply_finalizer_llm_failed": "⑥ 收口降级",
    "vision_skipped": "视觉通道跳过",
    "vision_input_failed": "视觉通道降级",
}

_HIDDEN_STAGES: frozenset[str] = frozenset(
    {
        "pipeline_start",
        "followup_detected",
        "tool_catalog",
        "tool_catalog_warning",
        "candidate_selector",
        "candidate_selector_answer",
        "pending_state_persisted",
        "pending_state_persist_failed",
        "planner_mismatch_blocked",
    }
)

_TOOL_STAGES: frozenset[str] = frozenset(
    {
        "tool_runner",
        "tool_runner_retry",
        "tool_runner_retry_exhausted",
        "tool_runner_fast_fail",
        "tool_runner_batch_short_circuit",
        "tool_runner_argument_failed",
        "react_executor",
    }
)

_OK_STATUS = {"ok", "success", "done", "passed"}
_FAIL_STATUS = {"failed", "error", "blocked"}
_SKIP_STATUS = {"skipped", "dropped"}

_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(bearer|token|api[-_]?key|secret|password)\s*[:=]\s*\S+"),
    re.compile(r"\b(?:sk|oh|ak|aksk)-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{12,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\."),
)


def redact_display_text(text: Any, limit: int = MAX_THINKING_BLOCK_CHARS) -> str:
    value = str(text or "").strip()
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub("***", value)
    return value if len(value) <= limit else value[: limit - 3] + "..."


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _status_of(entry: dict[str, Any]) -> str:
    status = entry.get("status")
    if isinstance(status, (list, tuple)):
        values = [str(item or "").strip().lower() for item in status]
        if any(item in _FAIL_STATUS for item in values):
            return "failed"
        if any(item in _OK_STATUS for item in values):
            return "ok"
        if values and all(item in _SKIP_STATUS for item in values):
            return "skipped"
        return ""
    if isinstance(status, str):
        value = status.strip().lower()
        if value in _OK_STATUS:
            return "ok"
        if value in _FAIL_STATUS:
            return "failed"
        if value in _SKIP_STATUS:
            return "skipped"
        return ""
    if isinstance(entry.get("passed"), bool):
        return "ok" if entry["passed"] else "failed"
    if isinstance(entry.get("admitted"), bool):
        return "ok" if entry["admitted"] else "failed"
    return ""


def _tool_title(tool_id: Any) -> str:
    value = str(tool_id or "").strip()
    if not value:
        return ""
    try:
        definition = MCP_TOOLS.get_definition(value)
    except Exception:  # noqa: BLE001 - display must never break the pipeline
        definition = None
    return str(getattr(definition, "title", "") or "工具")


def _tool_titles(entry: dict[str, Any]) -> list[str]:
    raw = entry.get("executed") or entry.get("tool") or entry.get("tool_id")
    values: list[Any]
    if isinstance(raw, (list, tuple)):
        values = list(raw)
    elif raw:
        values = [raw]
    else:
        values = []
    titles: list[str] = []
    for item in values:
        title = _tool_title(item)
        if title and title not in titles:
            titles.append(title)
    return titles


def marks_tool_execution(entry: dict[str, Any]) -> bool:
    stage = str(entry.get("stage") or "")
    if stage not in _TOOL_STAGES:
        return False
    if stage == "tool_runner_argument_failed":
        return True
    raw = entry.get("executed") or entry.get("tool") or entry.get("tool_id")
    return bool(raw)


def _result_count(value: Any) -> int | None:
    if isinstance(value, (list, tuple)):
        return len(value)
    if not isinstance(value, dict):
        return None
    for key in ("items", "results", "rows", "records", "data", "list"):
        items = value.get(key)
        if isinstance(items, (list, tuple)):
            return len(items)
    total = value.get("total")
    if isinstance(total, int) and total >= 0:
        return total
    for key in ("result_count", "count"):
        count = value.get(key)
        if isinstance(count, int) and count >= 0:
            return count
    return None


def _step_count(plan: Any) -> tuple[int, int]:
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list):
        return 0, 0
    tool_steps = sum(1 for step in steps if isinstance(step, dict) and step.get("tool_id"))
    return len(steps), tool_steps


def _summary(
    stage: str,
    status: str,
    tools: list[str],
    result_count: int | None,
    step_count: int,
    tool_step_count: int,
    entry: dict[str, Any],
) -> str:
    if stage == "pipeline_entry":
        return "管道装配完成" if status != "failed" else "管道装配失败"
    if stage == "pipeline_short_circuit":
        return "命中前置规则，直接收口"
    if stage == "planner":
        return f"生成计划：{step_count} 步（工具调用 {tool_step_count} 步）"
    if stage == "react_replan":
        return f"第 {_as_int(entry.get('round'))} 轮重新规划"
    if stage == "planner_checkpoint":
        return "检查计划是否继续推进"
    if stage in {"tool_runner", "react_executor", "react_task"}:
        if tools:
            suffix = f"，返回 {result_count} 条" if result_count is not None else ""
            state = {"ok": "成功", "failed": "失败", "skipped": "跳过"}.get(status, "完成")
            return f"调用「{tools[0]}」{state}{suffix}"
        return "本轮未调用工具"
    if stage in {"tool_runner_retry", "tool_runner_retry_exhausted"}:
        return f"重试「{tools[0]}」" if tools else "工具重试"
    if stage == "tool_runner_argument_failed":
        return f"「{tools[0]}」参数生成失败" if tools else "工具参数生成失败"
    if stage == "tool_runner_placeholder_blocked":
        return f"「{tools[0]}」参数含未解析占位符，已拦截" if tools else "参数含未解析占位符，已拦截"
    if stage == "reviewer":
        if status == "ok":
            return "审查通过，收口回复"
        if status == "failed":
            return "审查未通过"
        return "完成审查"
    if stage == "react_stalled":
        return "无可新增证据，停止循环"
    if stage == "react_timeout":
        return "执行超时，进入收口"
    if stage == "review_timeout":
        return "审查超时，降级收口"
    if stage.startswith("reply_finalizer"):
        if stage == "reply_finalizer_llm_failed" or status in _FAIL_STATUS:
            return "收口降级"
        return "生成回复"
    if stage in ("a2a", "a2a_thinking"):
        return str(entry.get("summary") or "")
    if stage.startswith("vision_"):
        return "视觉通道降级"
    if stage == "pipeline_failed":
        return "管道异常，降级回复"
    return ""


def _step_key(stage: str, entry: dict[str, Any]) -> str:
    """Stable identity shared by a stage's running and completed projections."""
    step_id = str(entry.get("step_id") or "").strip()
    if step_id:
        return f"{stage}:{step_id}"
    raw = entry.get("executed") or entry.get("tool") or entry.get("tool_id")
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else ""
    tool = str(raw or "").strip()
    if tool:
        return f"{stage}:{tool}"
    round_no = _as_int(entry.get("round") or entry.get("replan_round"))
    return f"{stage}:{round_no}"


def project_step(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Return the sanitized display payload for one trace entry, or None."""
    if not isinstance(entry, dict):
        return None
    stage = str(entry.get("stage") or "").strip()
    if not stage or stage in _HIDDEN_STAGES:
        return None
    status = _status_of(entry)
    tools = _tool_titles(entry)
    result_count = _result_count(entry.get("structured_output"))
    step_count, tool_step_count = _step_count(entry.get("plan"))
    title = _STAGE_TITLES.get(stage) or stage_display_title(stage)
    return {
        "display": True,
        "stage": stage,
        "step_key": _step_key(stage, entry),
        "title": title,
        "status": status,
        "duration_ms": _as_int(entry.get("duration_ms")),
        "elapsed_ms": _as_int(entry.get("elapsed_ms")),
        "round": _as_int(entry.get("round") or entry.get("replan_round")),
        "tool": tools[0] if tools else "",
        "tool_count": len(tools),
        "result_count": result_count,
        "step_count": step_count,
        "reused": bool(entry.get("reused")),
        "retry_count": _as_int(entry.get("retry_count") or entry.get("attempt")),
        "error_code": str(entry.get("error_code") or ""),
        "summary": _summary(
            stage,
            status,
            tools,
            result_count,
            step_count,
            tool_step_count,
            entry,
        ),
    }


_RUNNING_SUMMARIES: dict[str, str] = {
    "planner": "正在生成计划…",
    "planner_replan": "正在重新规划…",
    "reviewer": "正在审查执行结果…",
    "reply_finalizer": "正在生成回复…",
    "reply_finalizer_plugin": "正在生成回复…",
}


def project_step_running(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Sanitized projection for a stage-start announcement (status=running)."""
    if not isinstance(entry, dict):
        return None
    stage = str(entry.get("stage") or "").strip()
    if not stage or stage in _HIDDEN_STAGES:
        return None
    tools = _tool_titles(entry)
    stream_chars = _as_int(entry.get("stream_chars"))
    if stage in _TOOL_STAGES:
        summary = f"正在调用「{tools[0]}」…" if tools else "正在执行工具…"
    elif stage == "react_task":
        summary = (
            f"正在执行子任务…（已生成 {stream_chars} 字）"
            if stream_chars > 0
            else "正在执行子任务…"
        )
    elif stage in ("a2a", "a2a_thinking"):
        summary = str(entry.get("summary") or "") or "正在执行…"
    else:
        summary = _RUNNING_SUMMARIES.get(stage, "正在执行…")
    payload = {
        "display": True,
        "stage": stage,
        "step_key": _step_key(stage, entry),
        "title": _STAGE_TITLES.get(stage) or stage_display_title(stage),
        "status": "running",
        "duration_ms": 0,
        "elapsed_ms": _as_int(entry.get("elapsed_ms")),
        "round": _as_int(entry.get("round") or entry.get("replan_round")),
        "tool": tools[0] if tools else "",
        "tool_count": len(tools),
        "result_count": None,
        "step_count": 0,
        "reused": False,
        "retry_count": 0,
        "error_code": "",
        "summary": summary,
    }
    if stream_chars > 0:
        payload["stream_chars"] = stream_chars
    return payload


class ReasoningCollector:
    """Buffers model thinking until we know the turn may safely expose it."""

    def __init__(self, emit: Callable[[dict[str, Any]], None], *, enabled: bool) -> None:
        self._emit = emit
        self._enabled = enabled
        self._pending: list[dict[str, str]] = []
        self._index = 0
        self._total = 0
        self._state = "pending"  # pending | visible | suppressed

    @property
    def enabled(self) -> bool:
        return self._enabled

    def add(self, call_point: str, text: str) -> None:
        if not self._enabled or self._state == "suppressed":
            return
        if call_point not in ALLOWED_CALL_POINTS:
            return
        cleaned = redact_display_text(text)
        if not cleaned:
            return
        block = {"call_point": call_point, "stage": call_point, "text": cleaned}
        if self._state == "visible":
            # Some vendors interleave reasoning with content; keep streaming it.
            self._emit_block(block)
            return
        self._pending.append(block)

    def suppress(self, reason: str = "tool_used") -> None:
        if not self._enabled or self._state == "suppressed":
            return
        self._pending.clear()
        self._state = "suppressed"
        self._emit(
            {
                "text": "",
                "call_point": "",
                "stage": "",
                "index": 0,
                "suppressed": True,
                "reason": reason,
            }
        )

    def flush(self) -> None:
        if not self._enabled or self._state != "pending":
            return
        self._state = "visible"
        pending, self._pending = self._pending, []
        for block in pending:
            self._emit_block(block)

    def finish(self) -> None:
        self.flush()

    def _emit_block(self, block: dict[str, str]) -> None:
        if self._total >= MAX_THINKING_TOTAL_CHARS:
            return
        remaining = MAX_THINKING_TOTAL_CHARS - self._total
        text = block["text"][: min(MAX_THINKING_BLOCK_CHARS, remaining)]
        if not text:
            return
        self._total += len(text)
        self._index += 1
        self._emit(
            {
                "text": text,
                "call_point": block["call_point"],
                "stage": block["stage"],
                "index": self._index,
                "suppressed": False,
            }
        )