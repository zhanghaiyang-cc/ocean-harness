"""Tool-package (zipkit) admin API: upload/list/activate/toggle/restart/uninstall.

Upload returns a task id immediately; a harness-side poller registers the
package as a regular external MCP server once zipkit reports ``installed``.
"""

from __future__ import annotations

import asyncio
import io
import secrets
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import delete, select

from app.api.deps import CurrentUser, SessionDep, require_permission
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.mcp import ext_tools
from app.models.mcp_server import McpServer, McpServerTool
from app.models.tool_binding import ScenarioTool
from app.models.tool_config import McpToolConfig
from app.models.tool_tag import McpToolTag
from app.services import zipkit_client, zipkit_registry
from app.services.audit import current_actor, record_change
from app.services.mcp_servers import McpServerService

router = APIRouter(tags=["zipkit-packages"])

TOOLKIT_VIEW = require_permission("toolkit:view")
TOOLKIT_MANAGE = require_permission("toolkit:manage")

# task_id -> {status, pkg_id, tool_ids, warnings, error}
_TASKS: dict[str, dict[str, Any]] = {}


class ActivateBody(BaseModel):
    version: str


class ToggleBody(BaseModel):
    enabled: bool


async def _bound_scenario_ids(session, tool_ids: list[str], *, lock: bool = False) -> list[str]:
    if not tool_ids:
        return []
    stmt = select(ScenarioTool.scenario_id).where(ScenarioTool.tool_id.in_(tool_ids))
    if lock:
        stmt = stmt.with_for_update()
    rows = (await session.execute(stmt)).scalars().all()
    return sorted(set(rows))


async def _tool_ids_for_server(session, server_id: str) -> list[str]:
    return list(
        (
            await session.execute(
                select(McpServerTool.tool_id).where(McpServerTool.server_id == server_id)
            )
        ).scalars().all()
    )


@router.get(
    "/zipkit-packages",
    dependencies=[Depends(TOOLKIT_VIEW)],
)
async def list_packages(session: SessionDep, _user: CurrentUser) -> dict[str, Any]:
    client = zipkit_client.get_client()
    if client is None:
        return {"items": [], "enabled": False}
    packages = await client.list_packages()
    items: list[dict[str, Any]] = []
    for item in packages:
        slug = str(item.get("slug") or "")
        server = await zipkit_registry.find_by_slug(session, slug) if slug else None
        tool_ids = await _tool_ids_for_server(session, server.id) if server else []
        server_tools = (
            await McpServerService(session).list_tools(server.id) if server else []
        )
        items.append(
            {
                **item,
                "enabled": bool(item.get("enabled")) and bool(server and server.is_active),
                "tool_count": sum(1 for row in server_tools if not row.stale),
                "bound_scenario_ids": await _bound_scenario_ids(session, tool_ids),
                "last_error": item.get("last_error") or (server.last_error if server else ""),
            }
        )
    return {"items": items, "enabled": True}


@router.post(
    "/zipkit-packages/upload",
    dependencies=[Depends(TOOLKIT_MANAGE)],
)
async def upload_package(
    file: UploadFile = File(...),
    remark: str = Form(""),
) -> dict[str, Any]:
    client = zipkit_client.require_client()
    content = await file.read()
    result = await client.install(file.filename or "package.zip", content, remark)
    task_id = str(result.get("task_id") or "")
    if not task_id:
        raise ServiceError("工具包服务未返回任务 ID", 502)
    _TASKS[task_id] = {
        "status": "installing",
        "pkg_id": "",
        "slug": "",
        "version": "",
        "port": 0,
        "tool_ids": [],
        "warnings": [],
        "error": "",
    }
    asyncio.create_task(_poll_install(task_id))
    return {"task_id": task_id, "status": "installing"}


@router.get(
    "/zipkit-packages/tasks/{task_id}",
    dependencies=[Depends(TOOLKIT_VIEW)],
)
async def get_task(task_id: str) -> dict[str, Any]:
    task = _TASKS.get(task_id)
    if task is None:
        raise ServiceError("任务不存在", 404)
    return task


async def _poll_install(task_id: str) -> None:
    client = zipkit_client.get_client()
    if client is None:
        return
    task = _TASKS[task_id]
    try:
        while True:
            snapshot = await client.get_task(task_id)
            status = str(snapshot.get("status") or "")
            if status == "failed":
                task.update(
                    status="failed",
                    error=str(snapshot.get("error") or "安装失败"),
                    pkg_id=str(snapshot.get("pkg_id") or ""),
                )
                return
            if status == "installed":
                break
            await asyncio.sleep(2)
        pkg_id = str(snapshot.get("pkg_id") or "")
        slug = str(snapshot.get("slug") or "")
        port = int(snapshot.get("port") or 0)
        auto_enable = bool(snapshot.get("auto_enable", True))
        base_url = zipkit_client.base_url_for(pkg_id, port)
        async with SessionLocal() as session:
            registered = await zipkit_registry.register_and_sync(
                session,
                pkg_id=pkg_id,
                slug=slug,
                name=str(snapshot.get("name") or pkg_id),
                base_url=base_url,
                auto_enable=auto_enable,
            )
        task.update(
            status="installed",
            pkg_id=pkg_id,
            slug=slug,
            version=str(snapshot.get("version") or ""),
            port=port,
            tool_ids=registered["tool_ids"],
            warnings=list(snapshot.get("warnings") or []),
            error="",
        )
    except Exception as exc:  # noqa: BLE001 - surface to the polling UI
        task.update(status="failed", error=str(getattr(exc, "message", exc))[:500])


@router.post(
    "/zipkit-packages/{pkg_id}/activate",
    dependencies=[Depends(TOOLKIT_MANAGE)],
)
async def activate_package(
    pkg_id: str, payload: ActivateBody, session: SessionDep, _user: CurrentUser
) -> dict[str, Any]:
    client = zipkit_client.require_client()
    result = await client.activate(pkg_id, payload.version)
    port = int(result.get("port") or 0)
    await _switch_base_url(session, pkg_id, port)
    return {"ok": True, "active_version": payload.version}


@router.post(
    "/zipkit-packages/{pkg_id}/toggle",
    dependencies=[Depends(TOOLKIT_MANAGE)],
)
async def toggle_package(
    pkg_id: str, payload: ToggleBody, session: SessionDep, _user: CurrentUser
) -> dict[str, Any]:
    client = zipkit_client.require_client()
    result = await client.toggle(pkg_id, payload.enabled)
    server = await _server_for_pkg(session, pkg_id)
    if server is not None:
        if payload.enabled:
            port = int(result.get("port") or 0)
            await _switch_base_url(session, pkg_id, port)
        else:
            server.is_active = False
            await session.commit()
            await ext_tools.refresh()
    return {"ok": True, "enabled": payload.enabled}


@router.post(
    "/zipkit-packages/{pkg_id}/restart",
    dependencies=[Depends(TOOLKIT_MANAGE)],
)
async def restart_package(
    pkg_id: str, session: SessionDep, _user: CurrentUser
) -> dict[str, Any]:
    client = zipkit_client.require_client()
    result = await client.restart(pkg_id)
    port = int(result.get("port") or 0)
    await _switch_base_url(session, pkg_id, port)
    return {"ok": True, "port": port}


@router.delete(
    "/zipkit-packages/{pkg_id}",
    dependencies=[Depends(TOOLKIT_MANAGE)],
)
async def uninstall_package(
    pkg_id: str,
    session: SessionDep,
    _user: CurrentUser,
    purge: bool = Query(False),
) -> dict[str, Any]:
    client = zipkit_client.require_client()
    server = await _server_for_pkg(session, pkg_id)

    if server is not None and not purge:
        server.is_active = False
        await session.commit()
        await ext_tools.refresh()
        await client.uninstall(pkg_id, purge=False)
        return {"ok": True}

    if server is not None:
        # 停用先行：失败时最多停在“已停用”，不会指向被删进程。
        server.is_active = False
        await session.commit()
        tool_ids = await _tool_ids_for_server(session, server.id)
        if tool_ids:
            bound = await _bound_scenario_ids(session, tool_ids, lock=True)
            if bound:
                raise ServiceError(
                    f"工具包仍存在场景绑定，请先改绑后再清除：{', '.join(bound)}", 409
                )
            tag_count = len(
                (
                    await session.execute(
                        select(McpToolTag.id).where(McpToolTag.tool_id.in_(tool_ids))
                    )
                ).scalars().all()
            )
            await record_change(
                session,
                actor=current_actor(),
                action="bulk_delete",
                resource_type="McpToolTag",
                resource_id=pkg_id,
                label=server.name,
                changes={"count": {"old": 0, "new": tag_count}},
                source="bulk",
            )
            await session.execute(delete(McpToolTag).where(McpToolTag.tool_id.in_(tool_ids)))
        await client.uninstall(pkg_id, purge=True)
        config_tool_id = f"zipkit_{pkg_id}"
        config_count = len(
            (
                await session.execute(
                    select(McpToolConfig.tool_id).where(McpToolConfig.tool_id == config_tool_id)
                )
            ).scalars().all()
        )
        await record_change(
            session,
            actor=current_actor(),
            action="bulk_delete",
            resource_type="McpToolConfig",
            resource_id=pkg_id,
            label=server.name,
            changes={"count": {"old": 0, "new": config_count}},
            source="bulk",
        )
        await session.execute(
            delete(McpToolConfig).where(McpToolConfig.tool_id == config_tool_id)
        )
        if tool_ids:
            server_tool_count = len(
                (
                    await session.execute(
                        select(McpServerTool.id).where(McpServerTool.server_id == server.id)
                    )
                ).scalars().all()
            )
            await record_change(
                session,
                actor=current_actor(),
                action="bulk_delete",
                resource_type="McpServerTool",
                resource_id=server.id,
                label=server.name,
                changes={"count": {"old": 0, "new": server_tool_count}},
                source="bulk",
            )
            await session.execute(
                delete(McpServerTool).where(McpServerTool.server_id == server.id)
            )
        await session.delete(server)
        await session.commit()
        await ext_tools.refresh()
    else:
        await client.uninstall(pkg_id, purge=True)
    return {"ok": True}


@router.get(
    "/zipkit-packages/{pkg_id}/logs",
    dependencies=[Depends(TOOLKIT_VIEW)],
)
async def package_logs(
    pkg_id: str, _user: CurrentUser, limit: int = Query(200)
) -> dict[str, Any]:
    client = zipkit_client.require_client()
    return {"items": await client.logs(pkg_id, limit)}


@router.get(
    "/zipkit-packages/{pkg_id}/export",
    dependencies=[Depends(TOOLKIT_MANAGE)],
)
async def export_package(
    pkg_id: str, _user: CurrentUser, version: str = Query("")
) -> Response:
    client = zipkit_client.require_client()
    payload = await client.export(pkg_id, version)
    filename = f"{pkg_id}-{version or 'active'}.zip"
    return Response(
        content=io.BytesIO(payload).getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --------------------------------------------------------------- internals
async def _server_for_pkg(session, pkg_id: str) -> McpServer | None:
    marker = zipkit_registry.source_marker(pkg_id)
    rows = (await session.execute(select(McpServer))).scalars().all()
    for row in rows:
        if marker in (row.description or ""):
            return row
    return None


async def _switch_base_url(session, pkg_id: str, port: int) -> None:
    if not port:
        raise ServiceError("工具包服务未返回端口", 502)
    server = await _server_for_pkg(session, pkg_id)
    if server is None:
        return
    old_url = server.base_url
    base_url = zipkit_client.base_url_for(pkg_id, port)
    try:
        await zipkit_registry.switch_base_url(session, server, base_url)
    except Exception:
        server.base_url = old_url
        await session.commit()
        await ext_tools.refresh()
        raise


# ------------------------------------------------- slug uniqueness callback
internal_router = APIRouter(tags=["zipkit-internal"])


async def _require_master(authorization: str = Header("")) -> None:
    expected = get_settings().zipkit_token
    provided = authorization[len("Bearer "):] if authorization.lower().startswith("bearer ") else ""
    if not expected or not provided or not secrets.compare_digest(provided, expected):
        raise ServiceError("unauthorized", 401)


@internal_router.get("/internal/zipkit/check-slug")
async def check_slug(
    session: SessionDep,
    slug: str = Query(...),
    _guard: None = Depends(_require_master),
) -> dict[str, Any]:
    if not slug:
        raise ServiceError("缺少 slug 参数", 400)
    server = await zipkit_registry.find_by_slug(session, slug)
    if server is None:
        return {"available": True}
    owner = zipkit_registry.owner_pkg(server)
    return {"available": False, "owner_pkg": owner}