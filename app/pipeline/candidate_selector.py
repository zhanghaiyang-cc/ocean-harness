"""② Candidate selector: narrow the scenario's bound candidates to a task-relevant scope."""

from __future__ import annotations

import re
from typing import Any

from app.pipeline.context import PipelineContext
from app.pipeline.react_types import (
    CandidateSelection,
    CapabilityAnswer,
    CapabilityRequest,
)

TOKEN_SPLIT = re.compile(r"[\s,，。；;、/]+")


def should_bypass(
    tool_count: int,
    *,
    tool_threshold: int,
) -> bool:
    """Small scenarios skip filtering when the tool count is below its threshold."""
    return tool_count < tool_threshold


def _haystack(spec: dict[str, Any]) -> str:
    annotations = spec.get("annotations") if isinstance(spec.get("annotations"), dict) else {}
    return " ".join(
        str(item or "")
        for item in (spec.get("name"), annotations.get("title"), spec.get("description"))
    ).lower()


class CandidateSelector:
    """Baseline ②: pass every bound candidate through and mark the scope exhaustive.

    The real filtering algorithm is upgraded separately; only this class changes,
    the contract and the planner round-trip stay untouched.
    """

    async def select(
        self,
        ctx: PipelineContext,
        candidates: list[dict[str, Any]],
    ) -> CandidateSelection:
        selection = CandidateSelection(
            tools=list(candidates),
            exhaustive=True,
            reason="passthrough_baseline",
        )
        ctx.trace(
            "candidate_selector",
            exhaustive=True,
            tool_ids=[str(spec.get("name") or "") for spec in selection.tools],
            dropped_tools=0,
            reason=selection.reason,
        )
        return selection

    async def answer(
        self,
        ctx: PipelineContext,
        selection: CandidateSelection,
        requests: list[CapabilityRequest],
        *,
        pool_tools: list[dict[str, Any]],
    ) -> list[CapabilityAnswer]:
        if selection.exhaustive:
            answers = [
                CapabilityAnswer(
                    need=request.need,
                    found=False,
                    note="已提供全量候选；不在候选中的工具即未绑定，无法使用。",
                )
                for request in requests
            ]
        else:
            answers = [self._match(request, pool_tools) for request in requests]
        ctx.trace(
            "candidate_selector_answer",
            exhaustive=selection.exhaustive,
            needs=[item.need for item in requests],
            found=[item.found for item in answers],
            tool_ids=[tool_id for item in answers for tool_id in item.tool_ids],
        )
        return answers

    @staticmethod
    def _match(
        request: CapabilityRequest,
        pool_tools: list[dict[str, Any]],
    ) -> CapabilityAnswer:
        """Baseline placeholder matcher: literal token containment."""
        need = (request.need or "").strip().lower()
        tokens = [token for token in TOKEN_SPLIT.split(need) if len(token) >= 2]
        if not tokens:
            return CapabilityAnswer(need=request.need, note="empty_need")
        tool_ids = [
            str(spec.get("name") or "")
            for spec in pool_tools
            if any(token in _haystack(spec) for token in tokens)
        ]
        found = bool(tool_ids)
        return CapabilityAnswer(
            need=request.need,
            found=found,
            tool_ids=tool_ids,
            note="" if found else "no_match",
        )