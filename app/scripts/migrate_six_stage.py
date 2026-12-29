"""One-off data migration: drop the legacy intent slot and fill the five six-stage slots."""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

from sqlalchemy import select

from app.core.database import SessionLocal, dispose_engine, init_models
from app.mcp.models import PIPELINE_PLUGIN_SLOT_ORDER
from app.models.agent import AgentScenario
from app.models.tool_binding import ScenarioTool
from app.services.tool_bindings import ScenarioToolService

OLD_SLOT = "intent_recognizer"
DEFAULT_OLD_TOOL = "pipeline_default_intent_router"


async def _missing_slots(session: Any) -> list[dict[str, Any]]:
    scenarios = (await session.execute(select(AgentScenario))).scalars().all()
    rows = (await session.execute(select(ScenarioTool))).scalars().all()
    bound: dict[str, set[str]] = {}
    for row in rows:
        if row.slot:
            bound.setdefault(row.scenario_id, set()).add(row.slot)
    missing: list[dict[str, Any]] = []
    for scenario in scenarios:
        slots = bound.get(scenario.id, set())
        gap = [key for key in PIPELINE_PLUGIN_SLOT_ORDER if key not in slots]
        if gap:
            missing.append({"scenario_id": scenario.id, "missing": gap})
    return missing


async def migrate(*, dry_run: bool, force: bool) -> dict[str, Any]:
    await init_models()
    async with SessionLocal() as session:
        try:
            scenarios = (await session.execute(select(AgentScenario))).scalars().all()
            rows = (await session.execute(select(ScenarioTool))).scalars().all()
            old_rows = [row for row in rows if row.slot == OLD_SLOT]
            custom = sorted(
                {row.tool_id for row in old_rows if row.tool_id != DEFAULT_OLD_TOOL}
            )
            result: dict[str, Any] = {
                "scenarios": len(scenarios),
                "removed": len(old_rows),
                "created": 0,
                "missing": [],
                "custom_intent_plugins": custom,
                "aborted": False,
            }
            if custom and not force:
                result["aborted"] = True
                result["missing"] = await _missing_slots(session)
                return result
            if not dry_run:
                for row in old_rows:
                    await session.delete(row)
                await session.flush()
                service = ScenarioToolService(session)
                for scenario in scenarios:
                    outcome = await service.ensure_defaults(scenario.id)
                    result["created"] += len(outcome["created"])
                await session.commit()
            result["missing"] = await _missing_slots(session)
            return result
        except Exception:
            await session.rollback()
            raise


async def _run(*, dry_run: bool, force: bool) -> dict[str, Any]:
    try:
        return await migrate(dry_run=dry_run, force=force)
    finally:
        await dispose_engine()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Migrate scenarios from the five-stage intent slot to six-stage slots"
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    parser.add_argument(
        "--force",
        action="store_true",
        help="存在自定义 intent 插件时仍然继续删除旧槽位",
    )
    args = parser.parse_args()
    result = asyncio.run(_run(dry_run=args.dry_run, force=args.force))
    print(json.dumps(result, ensure_ascii=False))
    if result.get("aborted") or result.get("missing"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()