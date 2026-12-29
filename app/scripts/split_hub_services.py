#!/usr/bin/env python3
"""One-off split of the single OH Hub MCP server into 7 built-in services.

Run against a database where ``OH Hub`` (the aggregate ``/mcp`` endpoint) still
exists and the new Hub build (``/mcp/<service>``) is already running.

    python -m app.scripts.split_hub_services            # dry-run, read-only
    python -m app.scripts.split_hub_services --apply    # create/sync/rebind/delete old

What the apply step does, in one transaction:

  1. create one ``oh_mcp_server`` row per service (slug is derived from the
     service key, API headers copied from the old aggregate row)
  2. probe + store each service's tools (new ids: ``ext_<slug>_<tool>``)
  3. copy ``enabled`` / ``parallel_safe`` from the old tool rows
  4. rewrite ``oh_scenario_tool.tool_id`` and ``oh_mcp_tool_tag.tool_id``
  5. verify no reference to the old ids remains, then delete the old server

Tool config rows are keyed by ``config_key`` and are intentionally untouched.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
from dataclasses import dataclass

from sqlalchemy import delete, select

from app.core.config import settings
from app.core.database import SessionLocal
from app.mcp.ext_client import probe_tools
from app.mcp.ext_tools import build_tool_id, decode_headers
from app.models.mcp_server import McpServer, McpServerTool
from app.models.tool_binding import ScenarioTool
from app.models.tool_tag import McpToolTag
from app.services.mcp_servers import McpServerService


@dataclass(frozen=True)
class ServiceSpec:
    key: str
    name: str
    prefixes: tuple[str, ...] = ()
    names: tuple[str, ...] = ()

    def owns(self, tool_name: str) -> bool:
        return tool_name in self.names or any(
            tool_name.startswith(prefix) for prefix in self.prefixes
        )


SERVICES: tuple[ServiceSpec, ...] = (
    ServiceSpec("maps", "高德地图", prefixes=("amap_",)),
    ServiceSpec("pdd", "拼多多", prefixes=("pdd_",)),
    ServiceSpec("travel", "12306", prefixes=("railway_",)),
    ServiceSpec("host", "主机监控", prefixes=("host_",)),
    ServiceSpec("search", "联网搜索", names=("web_search", "multimodal_search")),
)


def _hub_base() -> str:
    return McpServerService.normalize_url(settings.hub_mcp_url)


def service_url(key: str) -> str:
    return f"{_hub_base()}/{key}"


def _slug_for(key: str, used: set[str]) -> str:
    digest = hashlib.sha1(f"oh-hub-service:{key}".encode()).hexdigest()
    for size in (6, 7, 8):
        candidate = digest[:size]
        if candidate not in used:
            return candidate
    raise SystemExit(f"cannot allocate a tool slug for service {key}")


def group_tools(names: list[str]) -> dict[str, list[str]]:
    """Map service key -> owned tool names; unmatched names are returned under ''."""
    grouped = {spec.key: [] for spec in SERVICES}
    for name in names:
        for spec in SERVICES:
            if spec.owns(name):
                grouped[spec.key].append(name)
                break
        else:
            grouped.setdefault("", []).append(name)
    grouped.setdefault("", [])
    return grouped


async def rebind_references(session, mapping: dict[str, str]) -> tuple[int, int]:
    """Rewrite scenario bindings and tags from old tool ids to new ones.

    If the target row already exists (rerun or manual pre-binding), the old row
    is removed instead of updated, so unique constraints stay satisfied.
    """
    bindings = 0
    tags = 0
    if not mapping:
        return bindings, tags

    old_bindings = (
        await session.execute(
            select(ScenarioTool).where(ScenarioTool.tool_id.in_(tuple(mapping)))
        )
    ).scalars().all()
    scenario_ids = {row.scenario_id for row in old_bindings}
    occupied_bindings = {
        (row.scenario_id, row.tool_id)
        for row in (
            await session.execute(
                select(ScenarioTool).where(ScenarioTool.scenario_id.in_(scenario_ids))
            )
        ).scalars()
    } if scenario_ids else set()
    for row in old_bindings:
        target = (row.scenario_id, mapping[row.tool_id])
        if target in occupied_bindings:
            await session.delete(row)
            continue
        row.tool_id = target[1]
        occupied_bindings.add(target)
        bindings += 1

    old_tags = (
        await session.execute(
            select(McpToolTag).where(McpToolTag.tool_id.in_(tuple(mapping)))
        )
    ).scalars().all()
    occupied_tags = {
        (row.tool_id, row.tag)
        for row in (
            await session.execute(
                select(McpToolTag).where(
                    McpToolTag.tool_id.in_(tuple(mapping.values()) + tuple(mapping))
                )
            )
        ).scalars()
    }
    for row in old_tags:
        target = (mapping[row.tool_id], row.tag)
        if target in occupied_tags:
            await session.delete(row)
            continue
        row.tool_id = target[0]
        occupied_tags.add(target)
        tags += 1
    return bindings, tags


async def _old_server(session) -> McpServer | None:
    rows = (await session.execute(select(McpServer))).scalars().all()
    for row in rows:
        if McpServerService.normalize_url(row.base_url) == _hub_base():
            return row
    return None


async def dry_run(session) -> int:
    old = await _old_server(session)
    if old is None:
        print("old aggregate OH Hub server not found — nothing to split")
        return 0
    headers = decode_headers(old.headers_cipher)
    old_tools = (
        await session.execute(
            select(McpServerTool).where(McpServerTool.server_id == old.id)
        )
    ).scalars().all()
    old_by_name = {row.remote_name: row for row in old_tools}
    used_slugs = {
        row.tool_slug
        for row in (await session.execute(select(McpServer))).scalars().all()
    }
    print(f"old server: {old.name} id={old.id} tools={len(old_tools)}")
    for spec in SERVICES:
        slug = _slug_for(spec.key, used_slugs)
        used_slugs.add(slug)
        tools = await probe_tools(service_url(spec.key), headers)
        owned = [tool for tool in tools if spec.owns(str(tool.get("name") or ""))]
        print(f"\n[{spec.key}] {spec.name} slug={slug} url={service_url(spec.key)} tools={len(owned)}")
        for tool in sorted(owned, key=lambda item: str(item.get("name"))):
            name = str(tool.get("name"))
            old_row = old_by_name.get(name)
            old_id = old_row.tool_id if old_row else "(new tool)"
            print(f"  {old_id} -> {build_tool_id(slug, name)}")
    unmatched = [name for name in old_by_name if not any(s.owns(name) for s in SERVICES)]
    if unmatched:
        print(f"\nWARNING: tools not owned by any service: {unmatched}")
    return 0


async def apply(session) -> int:
    old = await _old_server(session)
    if old is None:
        existing = {
            row.name: row for row in (await session.execute(select(McpServer))).scalars().all()
        }
        missing = [spec.name for spec in SERVICES if spec.name not in existing]
        if missing:
            raise SystemExit(f"old OH Hub missing and services incomplete: {missing}")
        print("old aggregate OH Hub server already removed — services are in place")
        return 0

    old_tools = (
        await session.execute(
            select(McpServerTool).where(McpServerTool.server_id == old.id)
        )
    ).scalars().all()
    old_by_name = {row.remote_name: row for row in old_tools}
    if not old_by_name:
        raise SystemExit("old OH Hub has no tools; run a sync first")

    used_slugs = {
        row.tool_slug
        for row in (await session.execute(select(McpServer))).scalars().all()
    }
    existing_servers = {
        row.name: row for row in (await session.execute(select(McpServer))).scalars().all()
    }
    service = McpServerService(session)
    new_rows: dict[str, McpServer] = {}
    new_tools: dict[str, McpServerTool] = {}
    for spec in SERVICES:
        slug = _slug_for(spec.key, used_slugs)
        used_slugs.add(slug)
        server = existing_servers.get(spec.name)
        if server is None:
            server = McpServer(
                name=spec.name,
                display_name=spec.name,
                tool_slug=slug,
                description=f"平台内置服务：{spec.name}",
                base_url=service_url(spec.key),
                headers_cipher=old.headers_cipher,
                headers_hint=old.headers_hint,
                is_active=True,
            )
            session.add(server)
            await session.flush()
        elif McpServerService.normalize_url(server.base_url) != service_url(spec.key):
            raise SystemExit(
                f"server name collision for {spec.name}: {server.base_url}"
            )
        synced = await service.sync(server.id)
        new_rows[spec.key] = synced
        tools = (
            await session.execute(
                select(McpServerTool).where(McpServerTool.server_id == synced.id)
            )
        ).scalars().all()
        for row in tools:
            new_tools[row.remote_name] = row
        print(f"[{spec.key}] {spec.name} synced tools={len(tools)}")

    mapping: dict[str, str] = {}
    for name, old_row in old_by_name.items():
        spec = next((s for s in SERVICES if s.owns(name)), None)
        if spec is None:
            raise SystemExit(f"tool {name} is not owned by any service")
        new_row = new_tools.get(name)
        if new_row is None:
            raise SystemExit(f"service {spec.key} did not advertise tool {name}")
        mapping[old_row.tool_id] = new_row.tool_id
        new_row.enabled = bool(old_row.enabled)
        new_row.parallel_safe = bool(old_row.parallel_safe)

    bindings, tags = await rebind_references(session, mapping)
    await session.flush()

    leftover_bindings = (
        await session.execute(
            select(ScenarioTool).where(ScenarioTool.tool_id.in_(tuple(mapping)))
        )
    ).scalars().all()
    leftover_tags = (
        await session.execute(
            select(McpToolTag).where(McpToolTag.tool_id.in_(tuple(mapping)))
        )
    ).scalars().all()
    if leftover_bindings or leftover_tags:
        raise SystemExit("old tool ids still referenced; aborting before delete")

    old_name = old.name
    await session.execute(delete(McpServerTool).where(McpServerTool.server_id == old.id))
    await session.delete(old)
    await session.commit()

    print(
        f"\nmigrated tools={len(mapping)} bindings={bindings} tags={tags} "
        f"old_server_deleted={old_name!r}"
    )
    for spec in SERVICES:
        print(f"  {spec.name}: {len(group_tools(list(old_by_name))[spec.key])} tools")
    return 0


async def main(apply_changes: bool) -> int:
    async with SessionLocal() as session:
        return await apply(session) if apply_changes else await dry_run(session)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry-run)")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.apply)))