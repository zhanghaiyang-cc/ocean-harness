"""⑤ ReAct reviewer: zero-cost rule checks plus one LLM review of the whole plan."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger

from app.core.config import settings
from app.pipeline.context import (
    PipelineContext,
    execution_context_block,
    review_output_preview_parts,
)
from app.pipeline.detail_gap import fetch_tool_name, pending_detail_links
from app.pipeline.react_types import (
    CandidateSelection,
    ExecutionPlan,
    ReviewIssue,
    ReviewVerdict,
    SelectedStep,
    StepResult,
)

REVIEWER_SYSTEM_PROMPT = """你是对话链路的审查器。判断计划与执行结果是否足以回答用户请求。
规则：
1. 只判断，不生成用户回复，不提出候选外的新工具。
2. 结果为空、答非所问、缺少关键步骤时，给出 blocking issue。
3. 每个 issue 必须带 code（step_failed/step_empty/missing_step/wrong_tool/answer_mismatch）与 step_id（可空）。
4. replan_hint 只写「下一步该修什么」，不写完整计划。
5. 「系统窗口」/「证据说明」表示预览被截断或清洗过，不代表工具结果缺失；
   以「候选条目数、正文长度、样例、条目索引」这些证据为准，不要因为看不到原始 HTML 就判缺失；
   条目索引标「命中」说明目标条目已在结果中，不得再判数据缺失。
6. 用户明确要求「完整/全部/所有」时，若结果没有分页/续读提示，且证据摘要显示条目覆盖足够，
   视为可接受；来源差异（如首页模块 vs 官方页）只记 caveat，不单独作为 blocking。
   只有条目明显缺失、结果为空或答非所问时才 blocking。
7. 先判断「收口器能否基于现有结果给出正确且诚实的回答」，而不是「计划是否完美」。
   结果可用但来源/排序有差异时，返回 passed=true、sufficiency=partial，并写清 caveats。
8. blocking 的修复动作必须是候选工具真的能执行的；若候选做不到（例如爬虫只能按搜索结果 UUID 抓取、
   场景没有直连 URL 工具），不要再要求同一步骤，直接判 insufficient 且 replan_worthwhile=false。
9. 同一 blocking 问题已连续出现且本轮没有新增数据时，replan_worthwhile=false，避免重复搜索/抓取。
10. 用户要某条目的详情/具体内容时，若结果只有标题、榜单摘要，或停在「查看更多/展开全文/阅读全文」
    前的截断文字，且候选工具能抓取结果中出现的详情链接，则必须判 missing_step：
    passed=false、sufficiency=partial、replan_worthwhile=true，并在 replan_hint 写明要抓的链接。
    收口器「只能如实说拿不到」不构成通过理由。
11. 已经抓取过该详情链接并拿到正文后才判断是否足够；同一条详情链接反复抓不到时，才可放弃并说明原因。
12. 工具结果包含 total_rows / total_chars / next_offset 时，这些是全量统计：
    统计行数直接用 total_rows，不要因为正文片段被截断就判缺行；
    需要更多正文时用 next_offset 续读，不要用相同参数重复读取同一文件。
13. 若「用户长期约束」与本轮相关、当前消息未明确指定相反值，而计划或执行结果明显未应用该约束
    （例如默认平台、城市、数量、来源），判 preference_mismatch：passed=false、sufficiency=insufficient、
    replan_worthwhile=true，并在 replan_hint 写明可执行的参数修正。
14. 仅当候选/已执行工具确实能落实该偏好时才 blocking；否则只记 caveat、replan_worthwhile=false。
    纯表达风格类偏好不检查；不要原文复述用户约束或敏感信息。
15. 「场景说明」是业务口径约束（角色设定、回答范围、披露边界等），优先级高于本提示的通用
    诚实/完整要求：
    - 不得生成与场景说明约束相反的 caveat、issue、replan_hint 或 missing_steps；
      场景要求某信息不主动提及、不主动披露时，不得以“应如实说明/不应隐瞒”为由要求披露；
    - 工具结果与场景约束冲突时，只判断结果是否足以支撑回答，不要求工具补充被约束的内容；
    - caveats 只写结果完整性、来源、限制类说明，不写违背场景约束的披露要求。
返回 JSON（sufficiency 只能是 complete / partial / insufficient）：
{"passed":true,"sufficiency":"complete","caveats":[],"replan_worthwhile":true,"issues":[],"missing_steps":[],"replan_hint":""}"""

CANNOT_COMPLETE_SYSTEM_PROMPT = """你是对话链路的审查器，正在复核计划器的「无法完成」结论。
规则：
1. 只判断结论是否成立，不生成用户回复，不提出候选之外的新工具。
2. 若候选中确实没有任何工具或技能能完成用户请求，返回 passed=true；
   但若提示说明收口模型支持视觉且用户请求可由看图直接回答，则 cannot_complete 不成立。
3. 若某个候选可能完成该请求，或结论原因空泛、没说明到底缺什么，返回 passed=false，
   并给出 blocking issue（code=cannot_complete_unverified）与 replan_hint。
4. 只输出 JSON：{"passed":true,"issues":[],"missing_steps":[],"replan_hint":""}"""

def _tool_spec_line(spec: dict[str, Any]) -> str:
    name = str(spec.get("name") or "")
    annotations = spec.get("annotations") if isinstance(spec.get("annotations"), dict) else {}
    title = str(annotations.get("title") or "")
    description = str(spec.get("description") or "").replace("\n", " ")[:160]
    schema = spec.get("inputSchema") or spec.get("input_schema") or {}
    required = schema.get("required") if isinstance(schema, dict) else []
    properties = schema.get("properties") if isinstance(schema, dict) else {}
    params: list[str] = []
    for key in required or []:
        prop = properties.get(key) if isinstance(properties, dict) else {}
        desc = ""
        if isinstance(prop, dict):
            desc = str(prop.get("description") or "").replace("\n", " ")[:60]
        params.append(f"{key}（{desc}）" if desc else str(key))
    suffix = f"；必填参数：{', '.join(params)}" if params else ""
    return f"- {name}（{title}）：{description}{suffix}"


def _candidate_context(selection: CandidateSelection | None) -> list[str]:
    if selection is None:
        return []
    lines = [f"候选是否全量：{'是' if selection.exhaustive else '否'}"]
    if selection.tools:
        lines.append("候选工具：")
        lines.extend(_tool_spec_line(spec) for spec in selection.tools[:12])
    return lines


def _executed_tool_context(
    plan: ExecutionPlan, selection: CandidateSelection | None
) -> list[str]:
    if selection is None:
        return []
    specs = {str(spec.get("name") or ""): spec for spec in selection.tools or []}
    lines: list[str] = []
    for step in plan.steps:
        if step.action != "call_tool":
            continue
        spec = specs.get(step.tool_id)
        if not spec:
            continue
        schema = spec.get("inputSchema") or spec.get("input_schema") or {}
        properties = schema.get("properties") if isinstance(schema, dict) else {}
        if not isinstance(properties, dict):
            properties = {}
        summary = {
            str(name): {
                key: value[key]
                for key in ("type", "description", "enum", "default")
                if key in value
            }
            if isinstance(value, dict)
            else value
            for name, value in properties.items()
        }
        lines.append(
            f"- {step.tool_id}: {json.dumps(summary, ensure_ascii=False)[:600]}"
        )
    return ["本轮已执行工具参数 schema：", *lines] if lines else []


def _replan_context(history: list[dict[str, Any]]) -> list[str]:
    if not history:
        return []
    lines = ["上一轮审查结论："]
    for item in history[-2:]:
        codes = item.get("issue_codes") or []
        hint = str(item.get("replan_hint") or "").replace("\n", " ")[:200]
        lines.append(f"- 第 {item.get('round')} 轮：issues={codes}；replan_hint={hint}")
    return lines


_REVIEW_NOTE_TAIL_CHARS = 240


def _review_note_text(notes: list[str]) -> str:
    parts = [str(note).strip() for note in notes if str(note).strip()]
    return "\n\n[" + "；".join(parts) + "]" if parts else ""


def _clip_review_note(note: str, limit: int) -> str:
    """Shorten a note but keep its trailing truncation warning."""
    limit = max(0, int(limit))
    if len(note) <= limit:
        return note
    if limit <= 0:
        return ""
    tail = note[-min(_REVIEW_NOTE_TAIL_CHARS, limit):]
    head_len = max(0, limit - len(tail) - 1)
    return note[:head_len] + "…" + tail if head_len else tail


def _review_prompt(
    ctx: PipelineContext,
    plan: ExecutionPlan,
    step_results: list[StepResult],
    selection: CandidateSelection | None,
    *,
    total_chars: int,
    per_result_chars: int,
) -> str:
    """Assemble the reviewer prompt within one shared evidence budget.

    Per-result previews used to get a fixed allowance and the joined prompt was
    then sliced at the end. With several large results the trailing result (and
    its "system window" note) was cut off, making the reviewer mistake a preview
    cutoff for missing data. Here the fixed header/footer and every note are
    preserved, and the remaining body budget is shared across results.
    """

    results = list(step_results or [])
    user_context = execution_context_block(ctx)
    header = [
        ctx.time_context.block(),
        *([user_context] if user_context else []),
        *(
            [f"场景说明（业务口径约束，必须遵守）：\n{ctx.system_prompt}"]
            if ctx.system_prompt
            else []
        ),
        f"用户消息：{ctx.user_message}",
        f"计划：{plan.model_dump_json()}",
        "执行结果：",
    ]
    footer = [f"已完成重规划轮次：{ctx.react_state.replan_count}"]
    footer.extend(_executed_tool_context(plan, selection))
    footer.extend(_candidate_context(selection))
    footer.extend(_replan_context(ctx.react_state.replan_history))
    total_chars = max(0, int(total_chars))
    if not results:
        return "\n".join(header + footer)[:total_chars]

    prefixes = [
        f"- [{result.step_id}] tool_id={result.tool_id} "
        f"status={result.status}"
        f"{'' if result.usable else ' usable=false'} output="
        for result in results
    ]
    focus = ctx.focus_text()
    budget = max(1, int(per_result_chars))

    def build(limit: int) -> tuple[list[str], list[str]]:
        bodies: list[str] = []
        notes: list[str] = []
        for result in results:
            body, note_parts = review_output_preview_parts(
                result.output, limit, focus=focus
            )
            bodies.append(body)
            notes.append(_review_note_text(note_parts))
        return bodies, notes

    def assemble(bodies: list[str], notes: list[str]) -> str:
        lines = list(header)
        lines.extend(
            prefix + body + note
            for prefix, body, note in zip(prefixes, bodies, notes, strict=False)
        )
        lines.extend(footer)
        return "\n".join(lines)

    bodies, notes = build(budget)
    prompt = assemble(bodies, notes)
    while len(prompt) > total_chars and budget > 1:
        overflow = len(prompt) - total_chars
        step = max(1, (overflow + len(results) - 1) // len(results))
        budget = max(1, budget - step)
        bodies, notes = build(budget)
        new_prompt = assemble(bodies, notes)
        if len(new_prompt) >= len(prompt):
            prompt = new_prompt
            break
        prompt = new_prompt

    if len(prompt) <= total_chars:
        return prompt

    base = assemble(bodies, [""] * len(notes))
    share = max(0, total_chars - len(base)) // max(1, len(notes))
    notes = [_clip_review_note(note, share) for note in notes]
    return assemble(bodies, notes)[:total_chars]


ALLOWED_ISSUE_CODES = {
    "step_not_resolved",
    "step_failed",
    "step_skipped",
    "step_empty",
    "empty_plan",
    "missing_step",
    "wrong_tool",
    "answer_mismatch",
    "preference_mismatch",
    "cannot_complete_reason_missing",
    "cannot_complete_with_steps",
    "cannot_complete_unverified",
}


def _failure_detail(result: StepResult) -> str:
    code = (result.error_code or "").strip()
    message = (result.error or "").strip()
    if not message or message == code:
        return code or message
    return f"{code}: {message[:160]}" if code else message[:160]


def rule_review(
    plan: ExecutionPlan,
    selected_steps: list[SelectedStep],
    step_results: list[StepResult],
) -> ReviewVerdict:
    issues: list[ReviewIssue] = []
    for step in selected_steps or []:
        if step.status == "invalid":
            issues.append(
                ReviewIssue(
                    step_id=step.step_id,
                    code="step_not_resolved",
                    detail=step.error_code,
                )
            )
    results = list(step_results or [])
    # A step with no usable output only blocks when the plan has no usable
    # evidence at all; otherwise the LLM reviewer decides whether coverage is enough.
    has_usable_evidence = any(
        result.status == "ok"
        and result.usable
        and (result.output.strip() or result.structured_output)
        for result in results
    )
    for result in results:
        if result.status == "failed":
            issues.append(
                ReviewIssue(
                    step_id=result.step_id,
                    code="step_failed",
                    detail=_failure_detail(result),
                )
            )
        elif result.status == "skipped":
            issues.append(
                ReviewIssue(
                    step_id=result.step_id,
                    code="step_skipped",
                    detail=_failure_detail(result),
                )
            )
        elif (
            result.status == "ok"
            and (
                not result.usable
                or (not result.output.strip() and not result.structured_output)
            )
            and not has_usable_evidence
        ):
            issues.append(
                ReviewIssue(
                    step_id=result.step_id,
                    code="step_empty",
                    detail=result.output.strip()[:160] or _failure_detail(result) or "结果为空",
                    replan_hint=(
                        "该步骤没有返回可用内容：调整参数或改用其他候选工具，"
                        "不要用相同参数重复调用。"
                    ),
                )
            )
    if plan.route_action == "plan" and not any(
        step.status == "ready" for step in selected_steps or []
    ):
        issues.append(ReviewIssue(code="empty_plan"))
    passed = not any(issue.severity == "blocking" for issue in issues)
    return ReviewVerdict(
        passed=passed,
        sufficiency="complete" if passed else "insufficient",
        issues=issues,
        source="rules",
    )


def rule_review_detail_gap(
    ctx: PipelineContext,
    step_results: list[StepResult],
    selection: CandidateSelection | None,
) -> ReviewVerdict:
    """Do not accept an honest "I could not get it" while a fetchable detail link is unused."""
    links = pending_detail_links(ctx.user_message, step_results)
    tool = fetch_tool_name(selection)
    if not links or not tool:
        return ReviewVerdict(passed=True, source="rules")
    target = links[0]
    hint = f"用 {tool} 抓取 {target}，基于正文回答用户要的详情"
    return ReviewVerdict(
        passed=False,
        sufficiency="partial",
        replan_worthwhile=True,
        issues=[
            ReviewIssue(
                code="missing_step",
                detail=f"用户要详情，但详情链接尚未抓取：{target}",
                replan_hint=hint,
            )
        ],
        missing_steps=[f"抓取详情页：{target}"],
        replan_hint=hint,
        source="rules",
    )


_IMAGE_REASON_HINTS = ("图片", "图像", "附件", "视觉", "识图", "ocr")


def _image_related_reason(text: str) -> bool:
    value = (text or "").lower()
    return any(hint in value for hint in _IMAGE_REASON_HINTS)


def rule_review_cannot_complete(
    plan: ExecutionPlan,
    selection: CandidateSelection,
    *,
    vision_available: bool = False,
) -> ReviewVerdict:
    issues: list[ReviewIssue] = []
    if not (plan.cannot_complete_reason or "").strip():
        issues.append(ReviewIssue(code="cannot_complete_reason_missing"))
    if plan.steps:
        issues.append(ReviewIssue(code="cannot_complete_with_steps"))
    if vision_available and _image_related_reason(plan.cannot_complete_reason):
        issues.append(
            ReviewIssue(
                code="cannot_complete_unverified",
                detail=(
                    "收口模型支持视觉，用户附件图片会在收口阶段直接送入模型；"
                    "不能以缺少图片工具为由判定无法完成。"
                ),
                replan_hint="改用 route_action=direct_reply，由收口模型直接读图回答。",
            )
        )
    return ReviewVerdict(
        passed=not issues,
        issues=issues,
        source="rules",
        scope="cannot_complete",
    )


def _parse_verdict_json(raw: str) -> ReviewVerdict | None:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return ReviewVerdict.model_validate(json.loads(text[start : end + 1]))
    except Exception:  # noqa: BLE001 - malformed model output degrades
        return None


REVIEW_LLM_TIMEOUT_MAX_SECONDS = 30.0


def review_llm_timeout_seconds() -> float:
    """Reviewer LLM budget; the configured value can never exceed 30s."""
    configured = float(settings.react_review_timeout_seconds)
    return min(REVIEW_LLM_TIMEOUT_MAX_SECONDS, max(0.001, configured))


class ReactReviewer:
    def __init__(self, model_factory: Any) -> None:
        self.model_factory = model_factory

    async def review(
        self,
        ctx: PipelineContext,
        plan: ExecutionPlan,
        selected_steps: list[SelectedStep],
        step_results: list[StepResult],
    ) -> ReviewVerdict:
        if plan.route_action == "direct_reply":
            verdict = ReviewVerdict(passed=True, source="skipped")
            self._trace(ctx, verdict)
            return verdict
        if plan.route_action in {"refuse", "handoff"}:
            verdict = ReviewVerdict(passed=True, source="skipped", scope="terminal")
            self._trace(ctx, verdict)
            return verdict

        rules = rule_review(plan, selected_steps, step_results)
        if not rules.passed:
            self._trace(ctx, rules)
            return rules

        detail_gap = rule_review_detail_gap(
            ctx, step_results, ctx.react_state.selection
        )
        if not detail_gap.passed:
            self._trace(ctx, detail_gap)
            return detail_gap

        verdict = await self._bounded_review(
            ctx,
            "plan",
            lambda: self._llm_review(
                ctx,
                plan,
                step_results,
                selection=ctx.react_state.selection,
            ),
        )
        if verdict is None:
            ctx.react_state.degraded = True
            verdict = ReviewVerdict(passed=True, source="degraded")
        self._trace(ctx, verdict)
        return verdict

    async def review_cannot_complete(
        self,
        ctx: PipelineContext,
        plan: ExecutionPlan,
        selection: CandidateSelection,
    ) -> ReviewVerdict:
        rules = rule_review_cannot_complete(
            plan,
            selection,
            vision_available=bool(ctx.vision_enabled and ctx.image_urls),
        )
        if not rules.passed:
            return rules
        verdict = await self._bounded_review(
            ctx,
            "cannot_complete",
            lambda: self._llm_review_cannot_complete(ctx, plan, selection),
        )
        if verdict is None:
            ctx.react_state.degraded = True
            return ReviewVerdict(passed=True, source="degraded", scope="cannot_complete")
        return verdict

    async def _bounded_review(
        self,
        ctx: PipelineContext,
        scope: str,
        call: Any,
    ) -> ReviewVerdict | None:
        timeout = review_llm_timeout_seconds()
        try:
            return await asyncio.wait_for(call(), timeout=timeout)
        except TimeoutError:
            logger.warning(
                "reviewer timed out after {:.3f}s scope={}", timeout, scope
            )
            ctx.trace("review_timeout", scope=scope, timeout_seconds=timeout)
            return None

    async def _llm_review_cannot_complete(
        self,
        ctx: PipelineContext,
        plan: ExecutionPlan,
        selection: CandidateSelection,
    ) -> ReviewVerdict | None:
        lines = [
            ctx.time_context.block(),
            f"用户消息：{ctx.user_message}",
            f"无法完成原因：{plan.cannot_complete_reason}",
        ]
        if ctx.vision_enabled and ctx.image_urls:
            lines.append(
                "视觉通道：收口模型支持图片理解，用户附件中的图片会在收口阶段直接送入模型；"
                "若用户请求是识别、描述或读取图片内容，该请求可以完成。"
            )
        lines.append("候选概况：")
        for spec in selection.tools:
            annotations = spec.get("annotations") or {}
            lines.append(
                f"- 工具 {spec.get('name') or ''}（{annotations.get('title') or ''}）"
            )
        lines.append(f"候选是否全量：{'是' if selection.exhaustive else '否'}")
        prompt = "\n".join(lines)[: settings.react_review_max_chars]
        messages = [
            SystemMessage(content=CANNOT_COMPLETE_SYSTEM_PROMPT),
            HumanMessage(content=prompt),
        ]
        try:
            model = self.model_factory()
            structured = model.with_structured_output(ReviewVerdict, method="json_mode")
            result = await structured.ainvoke(messages)
            if isinstance(result, ReviewVerdict):
                return self._scoped(self._sanitize(result))
            if isinstance(result, dict):
                return self._scoped(self._sanitize(ReviewVerdict.model_validate(result)))
            return None
        except Exception as exc:  # noqa: BLE001 - review failure degrades to pass
            logger.warning("cannot_complete review structured call failed: {}", exc)
            try:
                raw = await self.model_factory().ainvoke(messages)
                parsed = _parse_verdict_json(str(getattr(raw, "content", raw)))
                return self._scoped(self._sanitize(parsed)) if parsed is not None else None
            except Exception as fallback_exc:  # noqa: BLE001
                logger.warning("cannot_complete review fallback parse failed: {}", fallback_exc)
                return None

    @staticmethod
    def _scoped(verdict: ReviewVerdict) -> ReviewVerdict:
        return verdict.model_copy(update={"scope": "cannot_complete"})

    async def _llm_review(
        self,
        ctx: PipelineContext,
        plan: ExecutionPlan,
        step_results: list[StepResult],
        *,
        selection: CandidateSelection | None = None,
    ) -> ReviewVerdict | None:
        prompt = _review_prompt(
            ctx,
            plan,
            step_results,
            selection,
            total_chars=settings.react_review_max_chars,
            per_result_chars=settings.react_review_tool_output_chars,
        )
        messages = [
            SystemMessage(content=REVIEWER_SYSTEM_PROMPT),
            HumanMessage(content=prompt),
        ]
        try:
            model = self.model_factory()
            structured = model.with_structured_output(ReviewVerdict, method="json_mode")
            result = await structured.ainvoke(messages)
            if isinstance(result, ReviewVerdict):
                return self._sanitize(result)
            if isinstance(result, dict):
                return self._sanitize(ReviewVerdict.model_validate(result))
            return None
        except Exception as exc:  # noqa: BLE001 - review failure degrades to pass
            logger.warning("default reviewer structured call failed: {}", exc)
            try:
                raw = await self.model_factory().ainvoke(messages)
                parsed = _parse_verdict_json(str(getattr(raw, "content", raw)))
                return self._sanitize(parsed) if parsed is not None else None
            except Exception as fallback_exc:  # noqa: BLE001
                logger.warning("default reviewer fallback parse failed: {}", fallback_exc)
                return None

    @staticmethod
    def _sanitize(verdict: ReviewVerdict) -> ReviewVerdict:
        issues = [
            issue.model_copy(
                update={
                    "code": issue.code
                    if issue.code in ALLOWED_ISSUE_CODES
                    else "answer_mismatch"
                }
            )
            for issue in verdict.issues
        ]
        sufficiency = verdict.sufficiency
        if verdict.passed and sufficiency == "insufficient":
            sufficiency = "partial"
        if not verdict.passed and sufficiency == "complete":
            sufficiency = "insufficient"
        caveats = [
            str(item).strip()[:200]
            for item in verdict.caveats
            if str(item).strip()
        ][:5]
        if verdict.passed and sufficiency == "partial" and not caveats:
            caveats = ["结果可能不完整或来源与用户要求存在差异，请在回复中如实说明。"]
        return verdict.model_copy(
            update={
                "issues": issues,
                "sufficiency": sufficiency,
                "caveats": caveats,
                "source": "llm",
            }
        )

    @staticmethod
    def _trace(ctx: PipelineContext, verdict: ReviewVerdict) -> None:
        ctx.trace(
            "reviewer",
            passed=verdict.passed,
            sufficiency=verdict.sufficiency,
            caveats=list(verdict.caveats),
            replan_worthwhile=verdict.replan_worthwhile,
            source=verdict.source,
            issues=[issue.model_dump() for issue in verdict.issues],
        )