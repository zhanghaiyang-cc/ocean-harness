"""Tags for built-in MCP tools, seeded on startup and by init_db.

Only tools without any tag receive the defaults; once a tool has tags the
database is authoritative, so admin edits (including deletions) survive
restarts. Knowledge-base tools (``kb_<id>``) are generated at runtime and are
tagged with ``知识库`` by :func:`ensure_kb_tags`.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models.tool_tag import McpToolTag

KB_TOOL_TAG = "知识库"

# Renamed builtin tags: fold existing rows into the new name so databases
# seeded with the old label do not end up carrying both.
LEGACY_TAG_RENAMES: dict[str, str] = {
    "购物比价": "购物",
}

BUILTIN_TOOL_TAGS: dict[str, tuple[str, ...]] = {
    "基础包": (
        "multimodal_search",
        "oss_get_file",
        "oss_put_file",
        "oss_read_file",
        "web_fetch",
        "web_search",
    ),
    "文件操作": ("oss_get_file", "oss_put_file", "oss_read_file"),
    "网络信息": ("multimodal_search", "web_fetch", "web_search"),
    "购物": (
        "pdd_search_goods",
        "pdd_get_goods_detail",
        "pdd_explore_deals",
        "pdd_generate_promotion_url",
    ),
    "主机监控": (
        "host_overview",
        "host_memory",
        "host_disk",
        "host_top_processes",
        "host_service_status",
    ),
    "定时任务": ("scheduled_task_preview", "scheduled_task_create"),
    "出行": (
        "railway_station_lookup",
        "railway_search_tickets",
        "railway_interline_tickets",
        "railway_train_route",
        "amap_geocode",
        "amap_regeocode",
        "amap_ip_location",
        "amap_weather",
        "amap_text_search",
        "amap_around_search",
        "amap_place_detail",
        "amap_route_plan",
        "amap_distance",
    ),
}


async def _rename_legacy_tags(session: Any) -> int:
    merged = 0
    try:
        for old_tag, new_tag in LEGACY_TAG_RENAMES.items():
            rows = (
                (
                    await session.execute(
                        select(McpToolTag).where(McpToolTag.tag == old_tag)
                    )
                )
                .scalars()
                .all()
            )
            if not rows:
                continue
            existing = set(
                (
                    await session.execute(
                        select(McpToolTag.tool_id).where(McpToolTag.tag == new_tag)
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                if row.tool_id not in existing:
                    session.add(McpToolTag(tool_id=row.tool_id, tag=new_tag))
                    existing.add(row.tool_id)
                await session.delete(row)
                merged += 1
        if merged:
            await session.commit()
    except IntegrityError:
        await session.rollback()
        return 0
    return merged


async def ensure_builtin_tags(session: Any) -> dict[str, dict[str, Any]]:
    renamed = await _rename_legacy_tags(session)
    defaults: dict[str, list[str]] = {}
    for tag, tool_ids in BUILTIN_TOOL_TAGS.items():
        for tool_id in tool_ids:
            defaults.setdefault(tool_id, []).append(tag)
    tagged_tools = set(
        (await session.execute(select(McpToolTag.tool_id).distinct())).scalars().all()
    )
    added: dict[str, list[str]] = {}
    for tool_id, tags in defaults.items():
        if tool_id in tagged_tools:
            continue
        for tag in tags:
            session.add(McpToolTag(tool_id=tool_id, tag=tag))
            added.setdefault(tag, []).append(tool_id)
    if added:
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            added = {}
    return {
        "added": added,
        "renamed_tags": renamed,
        "total": sum(len(tool_ids) for tool_ids in BUILTIN_TOOL_TAGS.values()),
    }


async def ensure_kb_tags(session: Any) -> dict[str, Any]:
    """Idempotently tag every knowledge-base generated tool with ``知识库``."""
    from app.models.knowledge import KnowledgeBase

    kb_tool_ids = [
        tool_id
        for tool_id in (
            await session.execute(select(KnowledgeBase.tool_id))
        ).scalars().all()
        if tool_id
    ]
    existing = set(
        (
            await session.execute(
                select(McpToolTag.tool_id).where(McpToolTag.tag == KB_TOOL_TAG)
            )
        ).scalars().all()
    )
    added = [tool_id for tool_id in kb_tool_ids if tool_id not in existing]
    for tool_id in added:
        session.add(McpToolTag(tool_id=tool_id, tag=KB_TOOL_TAG))
    if added:
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            added = []
    return {"added": added, "tag": KB_TOOL_TAG, "total": len(kb_tool_ids)}