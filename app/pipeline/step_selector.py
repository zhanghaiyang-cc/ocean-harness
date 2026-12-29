"""Plan resolver: resolve plan steps into executable steps (no LLM).

Called by the orchestrator after planning; no longer a numbered stage.
"""

from __future__ import annotations

from typing import Any

from app.core.config import settings
from app.pipeline.context import PipelineContext
from app.pipeline.react_types import ExecutionPlan, PlanStep, SelectedStep
from app.pipeline.tool_catalog import find_spec, is_parallel_safe, spec_annotations


class StepSelector:
    async def select(
        self,
        ctx: PipelineContext,
        plan: ExecutionPlan,
        candidates: list[dict[str, Any]],
        *,
        prior_ids: set[str] | None = None,
    ) -> list[SelectedStep]:
        order = {
            step.step_id: index for index, step in enumerate(plan.steps)
        }
        seen: set[str] = set()
        selected: list[SelectedStep] = []
        for index, step in enumerate(plan.steps):
            if len(selected) >= settings.react_max_steps:
                break
            item = SelectedStep(
                step_id=step.step_id,
                action=step.action,
                tool_id=step.tool_id,
                task=step.task,
                params=dict(step.params),
                depends_on=list(step.depends_on),
                allow_batch=step.allow_batch,
                retry_of=step.retry_of,
                reason=step.reason,
            )
            error_code, error = self._validate(
                step, index, order, seen, prior_ids or set()
            )
            spec = find_spec(candidates, step.tool_id) if step.action == "call_tool" else None
            if not error_code and step.action == "call_tool" and spec is None:
                error_code, error = "tool_not_available", f"tool {step.tool_id} not bound"
            if not error_code:
                if step.action == "call_tool":
                    readonly = bool(spec_annotations(spec or {}).get("readOnlyHint"))
                    item.allow_batch = bool(step.allow_batch and readonly)
                    item.parallel_safe = is_parallel_safe(spec or {})
                else:
                    item.allow_batch = False
                    item.parallel_safe = False
            if error_code:
                item.status = "invalid"
                item.error_code = error_code
                item.error = error
            if step.step_id:
                seen.add(step.step_id)
            selected.append(item)
            ctx.trace(
                "tool_selector",
                step_id=item.step_id,
                tool_id=item.tool_id,
                status=item.status,
                error_code=item.error_code,
                parallel_safe=item.parallel_safe,
            )
        ctx.trace(
            "tool_selector",
            steps=[item.model_dump() for item in selected],
            ready=sum(1 for item in selected if item.status == "ready"),
            invalid=sum(1 for item in selected if item.status == "invalid"),
        )
        return selected

    @staticmethod
    def _validate(
        step: PlanStep,
        index: int,
        order: dict[str, int],
        seen: set[str],
        prior_ids: set[str],
    ) -> tuple[str, str]:
        if not step.step_id or step.step_id in seen:
            return "duplicate_step_id", f"empty or duplicate step_id: {step.step_id or '-'}"
        if step.action == "task" and not step.task.strip():
            return "task_empty", "task step requires a task description"
        for dependency in step.depends_on:
            if dependency in prior_ids:
                continue
            if dependency not in order:
                return "dependency_invalid", f"unknown dependency {dependency}"
            if dependency == step.step_id or order[dependency] >= index:
                return "dependency_invalid", f"dependency {dependency} is not before step"
        return "", ""