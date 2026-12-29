"""Build the prior-step context injected into tool argument generation."""

from __future__ import annotations

import json

from app.core.config import settings
from app.pipeline.react_types import StepResult


def _result_body(result: StepResult, item_chars: int) -> str:
    text = (result.output or "").strip()
    if not text and result.structured_output:
        try:
            text = json.dumps(result.structured_output, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(result.structured_output)
    if len(text) > item_chars:
        text = text[:item_chars] + "...(truncated)"
    return text


def build_prior_context(
    results: list[StepResult] | None,
    *,
    current_step_id: str,
    depends_on: list[str] | tuple[str, ...] = (),
    summary: str = "",
    max_items: int | None = None,
    item_chars: int | None = None,
    total_chars: int | None = None,
) -> str:
    if not settings.react_prior_context_enabled:
        return ""
    max_items = settings.react_prior_context_max_items if max_items is None else max_items
    item_chars = settings.react_prior_context_item_chars if item_chars is None else item_chars
    total_chars = settings.react_prior_context_total_chars if total_chars is None else total_chars

    usable: list[StepResult] = []
    for result in results or []:
        if result.step_id == current_step_id:
            continue
        if result.status != "ok" or not result.usable:
            continue
        if not (result.output or "").strip() and not result.structured_output:
            continue
        usable.append(result)

    dependency_order = {step_id: index for index, step_id in enumerate(depends_on or [])}
    dependencies = sorted(
        (item for item in usable if item.step_id in dependency_order),
        key=lambda item: dependency_order[item.step_id],
    )
    others = [item for item in usable if item.step_id not in dependency_order]
    ordered = (dependencies + others)[: max(0, int(max_items))]

    lines: list[str] = []
    prefix = ""
    if summary.strip():
        prefix = "阶段摘要（内部）：\n" + summary.strip()
        if len(prefix) > total_chars:
            prefix = prefix[:total_chars] + "...(truncated)"
    total = len(prefix) + (1 if prefix else 0)
    for result in ordered:
        body = _result_body(result, max(0, int(item_chars)))
        if not body:
            continue
        line = f"- [{result.step_id}] tool={result.tool_id or '-'} status=ok\n  {body}"
        if lines and total + len(line) + 1 > total_chars:
            continue
        lines.append(line)
        total += len(line) + 1
    body_text = "\n".join(lines)
    return f"{prefix}\n{body_text}" if prefix and body_text else prefix or body_text