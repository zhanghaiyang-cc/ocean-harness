"""Register zipkit packages as regular external MCP servers in the harness.

The tool pool itself is untouched: a package becomes an ``oh_mcp_server`` row
pointing at its loopback MCP endpoint, plus the usual tool rows and bindings.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.mcp import ext_tools
from app.models.base import new_id
from app.models.mcp_server import McpServer, McpServerTool
from app.services.mcp_servers import McpServerService

_MARKER_RE = re.compile(r"\[zipkit:([a-z0-9_]+)\]")
_SYNC_TIMEOUT_SECONDS = 10.0
_SYNC_CONCURRENCY = 4


def source_marker(pkg_id: str) -> str:
    return f"[zipkit:{pkg_id}]"


def owner_pkg(server: McpServer) -> str:
    match = _MARKER_RE.search(server.description or "")
    return match.group(1) if match else ""


async def find_by_slug(session: AsyncSession, slug: str) -> McpServer | None:
    return (
        await session.execute(select(McpServer).where(McpServer.tool_slug == slug))
    ).scalar_one_or_none()


async def find_by_pkg(session: AsyncSession, pkg_id: str) -> McpServer | None:
    marker = source_marker(pkg_id)
    rows = (await session.execute(select(McpServer))).scalars().all()
    for row in rows:
        if marker in (row.description or ""):
            return row
    return None


async def _unique_name(session: AsyncSession, base: str) -> str:
    candidate = base[:80]
    existing = set(
        (await session.execute(select(McpServer.name))).scalars().all()
    )
    if candidate not in existing:
        return candidate
    for index in range(2, 100):
        suffix = f"({index})"
        trimmed = base[: 80 - len(suffix)] + suffix
        if trimmed not in existing:
            return trimmed
    raise ServiceError("工具包服务名称冲突过多，请调整名称", 409)


async def register(
    session: AsyncSession,
    *,
    pkg_id: str,
    slug: str,
    name: str,
    base_url: str,
) -> McpServer:
    """Idempotent by slug: same package updates base_url, others raise 409."""
    server = await find_by_slug(session, slug)
    if server is not None:
        current_owner = owner_pkg(server)
        if current_owner and current_owner != pkg_id:
            raise ServiceError("slug 已被其他工具包占用", 409)
        if not current_owner:
            raise ServiceError("slug 已被其他外部服务占用", 409)
        server.base_url = base_url
        server.transport = "streamable_http"
        server.is_active = True
        await session.flush()
        return server

    # slug 永不改：同一 pkg_id 换了 slug 视为新包，必须拒绝。
    conflict = await find_by_pkg(session, pkg_id)
    if conflict is not None:
        raise ServiceError(
            f"该工具包已安装且 slug 为 {conflict.tool_slug}，slug 不可修改", 409
        )

    server = McpServer(
        id=new_id(),
        name=await _unique_name(session, f"工具包：{name}"),
        display_name="",
        tool_slug=slug,
        description=f"工具包：{name} {source_marker(pkg_id)}"[:500],
        base_url=base_url,
        transport="streamable_http",
        headers_cipher="",
        headers_hint="",
        auth_type="",
        is_active=True,
    )
    session.add(server)
    await session.flush()
    return server


async def set_active(session: AsyncSession, slug: str, active: bool) -> McpServer:
    server = await find_by_slug(session, slug)
    if server is None:
        raise ServiceError("工具包服务不存在", 404)
    server.is_active = bool(active)
    await session.flush()
    return server


async def _existing_remote_names(session: AsyncSession, server_id: str) -> set[str]:
    rows = (
        await session.execute(
            select(McpServerTool.remote_name).where(McpServerTool.server_id == server_id)
        )
    ).scalars().all()
    return set(rows)


async def switch_base_url(
    session: AsyncSession,
    server: McpServer,
    base_url: str,
    *,
    auto_enable_tools: set[str] | None = None,
) -> list[str]:
    """Write base_url, probe tools, then refresh the in-memory pool.

    Raises ``ServiceError`` when ``ext_tools.refresh()`` reports failure — the
    caller is expected to roll base_url back.
    """
    server.base_url = base_url
    server.transport = "streamable_http"
    server.is_active = True
    await session.commit()

    service = McpServerService(session)
    await service.sync(server.id)
    await session.commit()

    if auto_enable_tools:
        rows = (
            await session.execute(
                select(McpServerTool).where(McpServerTool.server_id == server.id)
            )
        ).scalars().all()
        changed = False
        for row in rows:
            if row.remote_name in auto_enable_tools and not row.stale and not row.enabled:
                row.enabled = True
                changed = True
        if changed:
            await session.commit()

    if not await ext_tools.refresh():
        raise ServiceError("工具池刷新失败，将在 60s 内自动生效", 500)

    rows = (
        await session.execute(
            select(McpServerTool.tool_id).where(McpServerTool.server_id == server.id)
        )
    ).scalars().all()
    return sorted(rows)


async def register_and_sync(
    session: AsyncSession,
    *,
    pkg_id: str,
    slug: str,
    name: str,
    base_url: str,
    auto_enable: bool = True,
) -> dict[str, Any]:
    """Full install-time registration: create/update row, probe, enable new tools."""
    server = await find_by_slug(session, slug)
    before = await _existing_remote_names(session, server.id) if server else set()

    server = await register(session, pkg_id=pkg_id, slug=slug, name=name, base_url=base_url)
    await session.commit()

    service = McpServerService(session)
    await service.sync(server.id)
    await session.commit()

    after_rows = (
        await session.execute(
            select(McpServerTool).where(McpServerTool.server_id == server.id)
        )
    ).scalars().all()
    new_names = {row.remote_name for row in after_rows if not row.stale} - before
    if auto_enable and new_names:
        for row in after_rows:
            if row.remote_name in new_names and not row.stale:
                row.enabled = True
        await session.commit()

    if not await ext_tools.refresh():
        raise ServiceError("已安装但工具池刷新失败，将在 60s 内自动生效", 500)

    return {
        "server_id": server.id,
        "tool_ids": sorted(row.tool_id for row in after_rows if not row.stale),
        "enabled_names": sorted(new_names) if auto_enable else [],
    }


async def sync_all() -> None:
    """Best-effort startup reconciliation against the zipkit management plane."""
    from app.services import zipkit_client

    client = zipkit_client.get_client()
    if client is None:
        return

    semaphore = asyncio.Semaphore(_SYNC_CONCURRENCY)

    async def _one(item: dict[str, Any]) -> None:
        async with semaphore:
            try:
                await _sync_one(item)
            except Exception as exc:  # noqa: BLE001 - startup must not fail
                logger.warning(
                    "[zipkit] sync_all pkg={} failed: {}", item.get("pkg_id"), str(exc)[:200]
                )

    try:
        packages = await asyncio.wait_for(client.list_packages(), timeout=_SYNC_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - zipkit may be down
        logger.warning("[zipkit] sync_all skipped: {}", str(exc)[:200])
        return

    await asyncio.gather(*[_one(item) for item in packages if item.get("enabled")])


async def _sync_one(item: dict[str, Any]) -> None:
    from app.core.database import SessionLocal
    from app.services import zipkit_client

    pkg_id = str(item.get("pkg_id") or "")
    slug = str(item.get("slug") or "")
    port = int(item.get("port") or 0)
    if not pkg_id or not slug or not port:
        return
    base_url = zipkit_client.base_url_for(pkg_id, port)
    async with SessionLocal() as session:
        await register_and_sync(
            session,
            pkg_id=pkg_id,
            slug=slug,
            name=str(item.get("name") or pkg_id),
            base_url=base_url,
            auto_enable=False,
        )