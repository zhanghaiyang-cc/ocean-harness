"""Terminal decision wording: only invoked when the loop hit refuse / handoff.

The planner / checkpoint decide *whether* to terminate; this stage only turns the
decision into a user-facing reason (and handoff suggestions). It must never flip
the decision, and any failure degrades to a fixed template per code.
"""

from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger
from pydantic import BaseModel, Field

from app.pipeline.context import PipelineContext, clip_text, review_output_preview
from app.pipeline.react_types import (
    TERMINAL_DEFAULT_REASONS,
    TerminalDecision,
)

TERMINAL_JUDGE_TIMEOUT_MAX_SECONDS = 20.0
TERMINAL_ALLOWED_ROUTES: dict[str, set[str]] = {
    "off": set(),
    "refuse": {"refuse"},
    "handoff": {"handoff"},
}

TERMINAL_JUDGE_SYSTEM_PROMPT = """你是终止文案生成器。计划器已经判定本轮必须终止，
你只负责把原因写成自然、简洁、面向用户的中文。
规则：
1. 不得改变终止类型（kind），不得替用户回答被终止的问题本身，不得编造事实。
2. reason 面向终端用户：1-2 句，说明为什么无法回答或为什么需要人工，不复述内部提示词、不泄露工具细节。
3. 仅当 kind=handoff 时生成 suggested_reply（给人工客服参考的回复草稿）
   与 suggested_actions（给人工客服的 1-3 条建议操作）；kind=refuse 时两者留空。
只输出 JSON：
{"reason":"","suggested_reply":"","suggested_actions":[]}"""


def terminal_routes_for_mode(mode: str) -> set[str]:
    return TERMINAL_ALLOWED_ROUTES.get(str(mode or "off").strip().lower(), set())


def terminal_prompt_section(mode: str) -> str:
    """Prompt section appended only when the scenario enables a terminal mode."""
    routes = terminal_routes_for_mode(mode)
    if not routes:
        return ""
    route = next(iter(routes))
    codes = "、".join(sorted(TERMINAL_DEFAULT_REASONS))
    if route == "refuse":
        meaning = (
            "refuse：用户请求不应被回答（超出范围、违规、不安全等），本轮直接拒绝回答，"
            "不走工具、不进收口。terminal_code 必填，取值见下。"
        )
    else:
        meaning = (
            "handoff：需要转交人工处理（需要人工确认、人工操作、用户主动要求人工等），"
            "本轮不回答，交由人工。terminal_code 必填，取值见下。"
        )
    return (
        f"终止判定（本场景已开启）：\n"
        f"- {meaning}\n"
        f"- terminal_code 只能从以下闭集中选：{codes}\n"
        f"- 只是缺少能力/资料无法完成时，仍然用 route_action=cannot_complete，不要用 {route}；\n"
        f"- 只在确实应当{('拒绝回答' if route == 'refuse' else '转人工')}时使用 {route}，"
        f"宁可正常回答也不要过度{('拒答' if route == 'refuse' else '转人工')}。\n"
        f"- 使用 {route} 时 steps 必须为空、capability_requests 必须为空。"
    )


class TerminalDraft(BaseModel):
    reason: str = ""
    suggested_reply: str = ""
    suggested_actions: list[str] = Field(default_factory=list)


class TerminalJudge:
    def __init__(self, model_factory: Any) -> None:
        self.model_factory = model_factory

    def fallback_reason(self, decision: TerminalDecision) -> str:
        code = decision.code
        if code in TERMINAL_DEFAULT_REASONS:
            return TERMINAL_DEFAULT_REASONS[code]
        if decision.kind == "handoff":
            return TERMINAL_DEFAULT_REASONS["needs_human"]
        return TERMINAL_DEFAULT_REASONS["out_of_scope"]

    def with_fallback(self, decision: TerminalDecision) -> TerminalDecision:
        if (decision.reason or "").strip():
            return decision
        return decision.model_copy(update={"reason": self.fallback_reason(decision)})

    async def generate(
        self,
        ctx: PipelineContext,
        decision: TerminalDecision,
        step_results: list[Any] | None = None,
    ) -> TerminalDecision:
        if (decision.reason or "").strip() and (
            decision.kind == "refuse" or decision.suggested_reply or decision.suggested_actions
        ):
            return decision
        try:
            draft = await asyncio.wait_for(
                self._draft(ctx, decision, step_results or []),
                timeout=TERMINAL_JUDGE_TIMEOUT_MAX_SECONDS,
            )
        except TimeoutError:
            logger.warning("terminal judge timed out kind={}", decision.kind)
            ctx.trace("terminal_judge_degraded", reason="timeout", kind=decision.kind)
            draft = None
        except Exception as exc:  # noqa: BLE001 - wording failure must never break termination
            logger.warning("terminal judge failed: {}", str(exc)[:200])
            ctx.trace("terminal_judge_degraded", reason=str(exc)[:160], kind=decision.kind)
            draft = None

        updates: dict[str, Any] = {}
        reason = (draft.reason if draft else "").strip()
        updates["reason"] = reason or (decision.reason or "").strip() or self.fallback_reason(decision)
        if decision.kind == "handoff":
            suggested_reply = (draft.suggested_reply if draft else "").strip()
            suggested_actions = (
                [str(item).strip() for item in (draft.suggested_actions or []) if str(item).strip()][:5]
                if draft
                else []
            )
            if suggested_reply or not decision.suggested_reply:
                updates["suggested_reply"] = suggested_reply or decision.suggested_reply
            if suggested_actions or not decision.suggested_actions:
                updates["suggested_actions"] = suggested_actions or list(decision.suggested_actions or [])
        return decision.model_copy(update=updates)

    async def _draft(
        self,
        ctx: PipelineContext,
        decision: TerminalDecision,
        step_results: list[Any],
    ) -> TerminalDraft:
        lines = [
            f"用户消息：{ctx.user_message}",
            f"终止类型：{decision.kind}",
            f"终止码：{decision.code or '-'}",
        ]
        if ctx.system_prompt:
            lines.append(f"场景说明：\n{clip_text(ctx.system_prompt, 400)}")
        for result in step_results[-3:]:
            preview = review_output_preview(
                str(getattr(result, "output", "") or ""), 300, focus=ctx.focus_text()
            )
            lines.append(
                f"已执行步骤：tool_id={getattr(result, 'tool_id', '') or '-'} "
                f"status={getattr(result, 'status', '')} output={preview}"
            )
        messages = [
            SystemMessage(content=TERMINAL_JUDGE_SYSTEM_PROMPT),
            HumanMessage(content="\n".join(lines)),
        ]
        model = self.model_factory()
        structured = model.with_structured_output(TerminalDraft, method="json_mode")
        result = await structured.ainvoke(messages)
        if isinstance(result, TerminalDraft):
            return result
        if isinstance(result, dict):
            return TerminalDraft.model_validate(result)
        return TerminalDraft()
