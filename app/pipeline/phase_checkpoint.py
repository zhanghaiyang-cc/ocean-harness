"""Internal planner checkpoint between phases (summary + next-phase decision)."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger

from app.core.config import settings
from app.pipeline.context import PipelineContext, clip_text, review_output_preview
from app.pipeline.detail_gap import fetch_tool_name, pending_detail_links
from app.pipeline.react_types import (
    TERMINAL_CODES,
    CandidateSelection,
    ExecutionPlan,
    PhaseDecision,
    StepResult,
)
from app.pipeline.terminal_judge import terminal_prompt_section, terminal_routes_for_mode

CHECKPOINT_SYSTEM_PROMPT = """你是多阶段任务的计划检查点。根据当前阶段的结果，判断是否还需要下一阶段。
规则：
1. 只判断与总结，不生成用户可见回复，不提出候选之外的新工具。
2. done：现有信息足以回答用户请求；若用户要的是「详情/具体内容」，仅拿到标题、指数、榜单摘要，
   或停在「查看更多」前的截断文字，不算足够。
3. continue：还需要下一阶段；必须写 next_focus（下一阶段要取什么、为什么候选工具能取得），不得重复已成功步骤。
4. cannot_complete：所有候选都做不到；必须写 cannot_complete_reason（缺什么、已经尝试过什么），该结论会交审查器复核。
5. summary：累积事实摘要，包含 step_id、工具、关键数值或结论；不写推理过程，不编造。
6. 「系统窗口」/「证据说明」只表示给模型的预览被截断，不代表工具结果缺失；
   以条目数、正文长度、样例为准，不要据此判定数据缺失或重复抓取。
7. 结果出现「查看更多」「展开全文」「阅读全文」等标记，说明源页仍有后续正文；
   当用户要的是某条目的详情时，不得判 done，应判 continue，并在 next_focus 写明
   用哪个候选工具、抓取结果中出现的哪个详情链接。
只输出 JSON：
{"next":"continue|done|cannot_complete","summary":"","next_focus":"","reason":"","cannot_complete_reason":""}"""


class PhaseCheckpoint:
    def __init__(self, model_factory: Any) -> None:
        self.model_factory = model_factory

    async def decide(
        self,
        ctx: PipelineContext,
        *,
        phase: int,
        max_phases: int,
        plan: ExecutionPlan,
        results: list[StepResult],
        summary: str,
        selection: CandidateSelection,
        replans_left: int,
    ) -> PhaseDecision | None:
        lines = [
            f"用户消息：{ctx.user_message}",
            f"当前阶段：{phase}/{max_phases}（剩余重规划次数：{replans_left}）",
            "当前阶段计划：",
        ]
        for step in plan.steps:
            lines.append(
                f"- [{step.step_id}] tool_id={step.tool_id or '-'} "
                f"action={step.action} depends_on={','.join(step.depends_on) or '-'} "
                f"task={clip_text(step.task, 120)}"
            )
        lines.append("本阶段结果：")
        for result in results:
            preview = review_output_preview(
                result.output,
                settings.react_planner_tool_output_chars,
                focus=ctx.focus_text(),
            )
            lines.append(
                f"- [{result.step_id}] tool_id={result.tool_id or '-'} "
                f"status={result.status} usable={result.usable} "
                f"output={preview}"
            )
        if summary:
            lines.append(
                "已完成阶段摘要（内部，不要回显给用户）：\n"
                + clip_text(summary, settings.react_phase_summary_max_chars)
            )
        lines.append("候选工具：")
        for spec in selection.tools:
            lines.append(
                f"- {spec.get('name') or ''}: {clip_text(spec.get('description'), 160)}"
            )
        prompt = "\n".join(lines)[: settings.react_review_max_chars]
        system_prompt = CHECKPOINT_SYSTEM_PROMPT
        section = terminal_prompt_section(ctx.terminal_mode)
        if section:
            system_prompt = f"{system_prompt}\n\n{section}"
        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=prompt),
        ]
        try:
            model = self.model_factory()
            structured = model.with_structured_output(PhaseDecision, method="json_mode")
            result = await structured.ainvoke(messages)
            if isinstance(result, PhaseDecision):
                return self._guard_detail_gap(
                    self._sanitize(result, ctx.terminal_mode), ctx, results, selection
                )
            if isinstance(result, dict):
                return self._guard_detail_gap(
                    self._sanitize(PhaseDecision.model_validate(result), ctx.terminal_mode),
                    ctx,
                    results,
                    selection,
                )
            return None
        except Exception as exc:  # noqa: BLE001 - checkpoint failure degrades to reviewer
            logger.warning("planner checkpoint failed: {}", exc)
            return None

    @staticmethod
    def _guard_detail_gap(
        decision: PhaseDecision,
        ctx: PipelineContext,
        results: list[StepResult],
        selection: CandidateSelection,
    ) -> PhaseDecision:
        """A teaser plus an unfetched detail link is never enough for "show me the details"."""
        if decision.next != "done":
            return decision
        links = pending_detail_links(ctx.user_message, results)
        tool = fetch_tool_name(selection)
        if not links or not tool:
            return decision
        targets = "；".join(links[:3])
        return decision.model_copy(
            update={
                "next": "continue",
                "summary": decision.summary
                or "本阶段已定位目标条目，但详情正文尚未抓取。",
                "next_focus": f"用 {tool} 抓取以下详情链接，读取正文后再决定是否足够：{targets}",
                "reason": "detail_link_not_fetched",
            }
        )

    @staticmethod
    def _sanitize(decision: PhaseDecision, terminal_mode: str = "off") -> PhaseDecision:
        updates: dict[str, Any] = {}
        if decision.next == "continue":
            if not decision.summary.strip() or not decision.next_focus.strip():
                updates["next"] = "done"
        elif decision.next == "cannot_complete":
            if not decision.cannot_complete_reason.strip():
                updates["next"] = "done"
        elif decision.next in {"refuse", "handoff"}:
            allowed = terminal_routes_for_mode(terminal_mode)
            code = (decision.terminal_code or "").strip().lower()
            if decision.next not in allowed or code not in TERMINAL_CODES:
                updates["next"] = "done"
            else:
                updates["terminal_code"] = code
        if updates:
            updates["reason"] = decision.reason or "checkpoint_sanitized"
            return decision.model_copy(update=updates)
        return decision