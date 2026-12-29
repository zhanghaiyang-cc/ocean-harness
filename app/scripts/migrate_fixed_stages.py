"""One-off migration: retire ②③⑤ plugin slots and keep only ① and ⑥ swappable.

Removes scenario bindings for planner / tool_selector / reviewer, drops orphaned
plugin-level LLM bindings, then re-runs ensure_defaults so every scenario has
the gatekeeper and the SSE reply finalizer.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

from sqlalchemy import select

from app.core import llm_registry
from app.core.database import SessionLocal, dispose_engine, init_models
from app.mcp.models import PIPELINE_PLUGIN_SLOT_ORDER
from app.mcp.registry import MCP_TOOLS
from app.models.agent import AgentScenario
from app.models.llm import LlmBinding
from app.models.tool_binding import ScenarioTool
from app.services.tool_bindings import ScenarioToolService

RETIRED_SLOTS = ("planner", "tool_selector", "reviewer")
RETIRED_TOOL_IDS = (
    "pipeline_default_planner",
    "pipeline_default_tool_selector",
    "pipeline_default_reviewer",
)


def _is_retired(row: ScenarioTool) -> bool:
    return row.slot in RETIRED_SLOTS or row.tool_id in RETIRED_TOOL_IDS


def _is_orphan_plugin_binding(binding: LlmBinding) -> bool:
    if not llm_registry.is_plugin_call_point(binding.call_point):
        return False
    plugin_id = llm_registry.plugin_id_from_call_point(binding.call_point)
    definition = MCP_TOOLS.get_definition(plugin_id)
    return definition is None or not definition.plugin_type


def _count_by(rows: list[ScenarioTool], attr: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        key = str(getattr(row, attr) or "")
        counts[key] = counts.get(key, 0) + 1
    return counts


async def migrate(*, dry_run: bool) -> dict[str, Any]:
    await init_models()
    async with SessionLocal() as session:
        try:
            scenarios = (await session.execute(select(AgentScenario))).scalars().all()
            rows = (await session.execute(select(ScenarioTool))).scalars().all()
            bindings = (await session.execute(select(LlmBinding))).scalars().all()

            retired = [row for row in rows if _is_retired(row)]
            orphan_bindings = [binding for binding in bindings if _is_orphan_plugin_binding(binding)]

            bound_slots: dict[str, set[str]] = {}
            for row in rows:
                if row.slot and not _is_retired(row):
                    bound_slots.setdefault(row.scenario_id, set()).add(row.slot)
            missing_before = sum(
                1
                for scenario in scenarios
                for slot in PIPELINE_PLUGIN_SLOT_ORDER
                if slot not in bound_slots.get(scenario.id, set())
            )

            result: dict[str, Any] = {
                "scenarios": len(scenarios),
                "removed_binding_rows": len(retired),
                "removed_by_slot": _count_by(retired, "slot"),
                "removed_by_tool_id": _count_by(retired, "tool_id"),
                "removed_llm_bindings": len(orphan_bindings),
                "orphan_call_points": sorted({binding.call_point for binding in orphan_bindings}),
                "created": 0 if not dry_run else missing_before,
                "missing": [],
                "dry_run": dry_run,
            }

            if not dry_run:
                for row in retired:
                    await session.delete(row)
                for binding in orphan_bindings:
                    await session.delete(binding)
                await session.flush()
                service = ScenarioToolService(session)
                for scenario in scenarios:
                    outcome = await service.ensure_defaults(scenario.id)
                    result["created"] += len(outcome["created"])
                await session.commit()

            remaining = (
                await session.execute(select(ScenarioTool))
            ).scalars().all()
            bound_after: dict[str, set[str]] = {}
            for row in remaining:
                if row.slot and not _is_retired(row):
                    bound_after.setdefault(row.scenario_id, set()).add(row.slot)
            result["missing"] = [
                {
                    "scenario_id": scenario.id,
                    "missing": [
                        slot
                        for slot in PIPELINE_PLUGIN_SLOT_ORDER
                        if slot not in bound_after.get(scenario.id, set())
                    ],
                }
                for scenario in scenarios
                if any(
                    slot not in bound_after.get(scenario.id, set())
                    for slot in PIPELINE_PLUGIN_SLOT_ORDER
                )
            ]
            return result
        except Exception:
            await session.rollback()
            raise


async def _run(*, dry_run: bool) -> dict[str, Any]:
    try:
        return await migrate(dry_run=dry_run)
    finally:
        await dispose_engine()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Retire planner/tool_selector/reviewer plugin slots and keep ①⑥"
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    args = parser.parse_args()
    result = asyncio.run(_run(dry_run=args.dry_run))
    print(json.dumps(result, ensure_ascii=False))
    if result.get("missing"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()