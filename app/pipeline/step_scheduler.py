"""Static dependency scheduler for ReAct steps (pure, no IO)."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.pipeline.react_types import SelectedStep, StepResult


@dataclass(frozen=True)
class ReadyWave:
    index: int
    indices: list[int]


@dataclass
class SchedulerPlan:
    waves: list[ReadyWave] = field(default_factory=list)
    invalid: dict[int, tuple[str, str]] = field(default_factory=dict)


def plan_waves(
    selected: list[SelectedStep],
    prior_results: list[StepResult] | None,
) -> SchedulerPlan:
    """Group executable steps into dependency waves, preserving plan order.

    Depends-on ids inside this plan are internal; ids that only exist in prior
    results are historical dependencies and must already have succeeded.
    """
    local = {step.step_id: index for index, step in enumerate(selected) if step.step_id}
    prior = {result.step_id: result for result in prior_results or []}
    invalid: dict[int, tuple[str, str]] = {}
    internal_deps: dict[int, list[int]] = {}

    for index, step in enumerate(selected):
        if step.status != "ready":
            invalid[index] = (step.error_code or "step_invalid", step.error or "step not ready")
            continue
        deps: list[int] = []
        blocked = False
        for dependency in step.depends_on:
            if dependency in local:
                deps.append(local[dependency])
                continue
            result = prior.get(dependency)
            if result is None:
                invalid[index] = ("dependency_invalid", f"unknown dependency {dependency}")
                blocked = True
                break
            if result.status != "ok" or not result.usable:
                invalid[index] = ("dependency_failed", f"dependency {dependency} did not succeed")
                blocked = True
                break
        if not blocked:
            internal_deps[index] = deps

    # A step whose dependency is itself non-executable cannot run either.
    changed = True
    while changed:
        changed = False
        for index, deps in list(internal_deps.items()):
            bad = next((dep for dep in deps if dep in invalid), None)
            if bad is not None:
                invalid[index] = (
                    "dependency_failed",
                    f"dependency {selected[bad].step_id} is not executable",
                )
                internal_deps.pop(index, None)
                changed = True

    wave_of: dict[int, int] = {}
    remaining = set(internal_deps)
    while remaining:
        progressed = False
        for index in sorted(remaining):
            deps = internal_deps[index]
            if all(dep in wave_of for dep in deps):
                wave_of[index] = 1 + max((wave_of[dep] for dep in deps), default=0)
                remaining.discard(index)
                progressed = True
        if not progressed:
            for index in sorted(remaining):
                invalid[index] = ("dependency_invalid", "dependency cycle")
            break

    grouped: dict[int, list[int]] = {}
    for index, wave in wave_of.items():
        grouped.setdefault(wave, []).append(index)
    waves = [
        ReadyWave(index=wave, indices=sorted(indices))
        for wave, indices in sorted(grouped.items())
    ]
    return SchedulerPlan(waves=waves, invalid=invalid)


def failed_dependencies(step: SelectedStep, failed_ids: set[str]) -> list[str]:
    return [dependency for dependency in step.depends_on if dependency in failed_ids]