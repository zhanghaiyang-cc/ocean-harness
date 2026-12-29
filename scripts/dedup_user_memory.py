"""Merge duplicate active memory items left behind before the dedup fix.

Dry-run by default; pass ``--apply`` to persist. Uses the same semantic gate as
ingest (embeddings recall + LLM relation judge), so contradictions such as
"回答用中文" vs "回答用英文" are left alone. Manual items are never retired.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.core import llm_registry  # noqa: E402
from app.core.database import SessionLocal, dispose_engine  # noqa: E402
from app.core.llm import get_chat_model  # noqa: E402
from app.models.end_user import EndUser, EndUserMemory  # noqa: E402
from app.services import memory_dedup  # noqa: E402
from app.services.llm_config import LlmConfigService  # noqa: E402


async def _load_llm_snapshot():
    async with SessionLocal() as session:
        return await LlmConfigService(session).load_snapshot()


def _model_client():
    return get_chat_model(call_point="profile_extractor", scenario_id="", temperature=0)


async def run(*, apply: bool, user_id: str = "", scope: str = "") -> dict:
    llm_registry.configure(_load_llm_snapshot)
    await llm_registry.refresh()
    model = _model_client()
    scanned = 0
    changed_users = 0
    merged_items = 0
    async with SessionLocal() as db:
        stmt = select(EndUserMemory.user_id, EndUserMemory.scope).where(
            EndUserMemory.status == "active"
        )
        if user_id:
            stmt = stmt.where(EndUserMemory.user_id == user_id)
        if scope:
            stmt = stmt.where(EndUserMemory.scope == scope)
        groups = sorted({(row[0], row[1]) for row in (await db.execute(stmt)).all()})
        for uid, group_scope in groups:
            scanned += 1
            items = list(
                (
                    await db.execute(
                        select(EndUserMemory).where(
                            EndUserMemory.user_id == uid,
                            EndUserMemory.scope == group_scope,
                            EndUserMemory.status == "active",
                        )
                    )
                )
                .scalars()
                .all()
            )
            decisions = await memory_dedup.plan_item_dedup(items, model)
            if not decisions:
                continue
            changed_users += 1
            merged_items += sum(len(d.get("merge_ids") or []) for d in decisions)
            for decision in decisions:
                print(
                    f"[{group_scope}] {uid}: keep={decision['keep_id']} "
                    f"merge={decision['merge_ids']} decision={decision['decision']} "
                    f"score={decision['score']} content={decision.get('content', '')[:60]}"
                )
            if apply:
                user = await db.get(EndUser, uid)
                applied = memory_dedup.apply_item_dedup(items, decisions)
                if applied and user is not None:
                    active = [item for item in items if item.status == "active"]
                    from app.services.user_memory import _renumber, render_profile

                    _renumber(active)
                    render_profile(user, active, scope=group_scope)
        if apply:
            await db.commit()
        else:
            await db.rollback()
    await dispose_engine()
    return {
        "dry_run": not apply,
        "scanned_groups": scanned,
        "changed_groups": changed_users,
        "merged_items": merged_items,
    }


async def _main(apply: bool, user_id: str, scope: str) -> None:
    result = await run(apply=apply, user_id=user_id, scope=scope)
    print(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Merge duplicate active user memory entries")
    parser.add_argument("--apply", action="store_true", help="persist merges (default dry-run)")
    parser.add_argument("--user-id", default="", help="limit to one end-user id")
    parser.add_argument("--scope", default="", choices=["", "app", "workstation"])
    args = parser.parse_args()
    asyncio.run(_main(args.apply, args.user_id, args.scope))
