from __future__ import annotations

import argparse
import asyncio

from app.core import llm_registry
from app.core.database import SessionLocal, dispose_engine, init_models
from app.mcp import kb_tools, result_modes
from app.mcp.admin_ops import ensure_ops_tags
from app.mcp.builtin_tags import ensure_builtin_tags, ensure_kb_tags
from app.scripts.seed import seed_builtin
from app.services.auth import AuthService
from app.services.llm_config import LlmConfigService


async def _load_llm_snapshot():
    async with SessionLocal() as session:
        return await LlmConfigService(session).load_snapshot()


async def _main(seed: bool) -> None:
    await init_models()
    llm_registry.configure(_load_llm_snapshot)
    async with SessionLocal() as session:
        await AuthService(session).ensure_admin()
        await LlmConfigService(session).ensure_bootstrap()
        await ensure_ops_tags(session)
        tags = await ensure_builtin_tags(session)
        print(f"tool tags: {tags}")
        kb_tags = await ensure_kb_tags(session)
        print(f"kb tags: {kb_tags}")
        if seed:
            result = await seed_builtin(session)
            print(f"seed: {result}")
    await llm_registry.refresh()
    await result_modes.load()
    kb_tools.configure(kb_tools.load_kb_tool_rows)
    await kb_tools.refresh()
    await dispose_engine()
    print("database initialized")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Create tables and optionally seed demo data")
    parser.add_argument("--seed", action="store_true", help="insert demo agent/scenario/tools")
    args = parser.parse_args()
    asyncio.run(_main(args.seed))
