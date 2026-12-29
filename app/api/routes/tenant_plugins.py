"""租户插件包管理 API：上传/列表/版本切换/启停/卸载/导出/执行日志。

信任边界 = 仅 mcp:manage 管理员可上传（非沙箱机制，见需求文档 §4.6）。
"""

from __future__ import annotations

import io

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select

from app.api.deps import CurrentPrincipal, SessionDep, require_permission
from app.core.errors import ServiceError
from app.core.scoping import ensure_agent_in_scope
from app.models.tool_binding import ScenarioTool
from app.tenant_plugins import executor, loader

router = APIRouter(tags=["tenant-plugins"])


class ActivateBody(BaseModel):
    version: str


class ToggleBody(BaseModel):
    enabled: bool


def _check_agent(agent_id: str, principal) -> None:
    if not agent_id:
        raise ServiceError("缺少必填参数 agent_id", 400)
    loader.validate_path_params(agent_id)
    ensure_agent_in_scope(principal.agent_scope, agent_id)


async def _bound_scenario_ids(session, tool_id: str) -> list[str]:
    rows = (
        await session.execute(select(ScenarioTool).where(ScenarioTool.tool_id == tool_id))
    ).scalars().all()
    return [row.scenario_id for row in rows]


@router.get(
    "/tenant-plugins",
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def list_plugins(
    session: SessionDep,
    principal: CurrentPrincipal,
    agent_id: str = Query(""),
):
    _check_agent(agent_id, principal)
    items = loader.list_agent_plugins(agent_id)
    for item in items:
        item["bound_scenario_ids"] = await _bound_scenario_ids(
            session, loader.tool_id_for(agent_id, item["plugin_id"])
        )
    return {"items": items}


@router.post(
    "/tenant-plugins/upload",
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def upload_plugin(
    session: SessionDep,
    principal: CurrentPrincipal,
    agent_id: str = Form(...),
    file: UploadFile = File(...),
):
    _check_agent(agent_id, principal)
    zip_bytes = await file.read()
    result = await loader.install(agent_id, zip_bytes)
    return {
        "plugin_id": result.plugin_id,
        "version": result.version,
        "tool_id": result.tool_id,
        "warnings": result.warnings,
    }


@router.post(
    "/tenant-plugins/{plugin_id}/activate",
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def activate_plugin(
    plugin_id: str,
    payload: ActivateBody,
    session: SessionDep,
    principal: CurrentPrincipal,
    agent_id: str = Query(""),
):
    _check_agent(agent_id, principal)
    loader.validate_path_params(agent_id, plugin_id, payload.version)
    return await loader.activate(agent_id, plugin_id, payload.version)


@router.post(
    "/tenant-plugins/{plugin_id}/toggle",
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def toggle_plugin(
    plugin_id: str,
    payload: ToggleBody,
    session: SessionDep,
    principal: CurrentPrincipal,
    agent_id: str = Query(""),
):
    _check_agent(agent_id, principal)
    loader.validate_path_params(agent_id, plugin_id)
    return await loader.toggle(agent_id, plugin_id, payload.enabled)


@router.delete(
    "/tenant-plugins/{plugin_id}",
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def uninstall_plugin(
    plugin_id: str,
    session: SessionDep,
    principal: CurrentPrincipal,
    agent_id: str = Query(""),
):
    _check_agent(agent_id, principal)
    loader.validate_path_params(agent_id, plugin_id)
    tool_id = loader.tool_id_for(agent_id, plugin_id)
    bound = await _bound_scenario_ids(session, tool_id)
    if bound:
        raise ServiceError(
            f"插件仍存在场景绑定，请先改绑后再卸载：{', '.join(sorted(bound))}", 409
        )
    return loader.uninstall(agent_id, plugin_id)


@router.get(
    "/tenant-plugins/{plugin_id}/export",
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def export_plugin(
    plugin_id: str,
    principal: CurrentPrincipal,
    agent_id: str = Query(""),
    version: str = Query(""),
):
    _check_agent(agent_id, principal)
    loader.validate_path_params(agent_id, plugin_id, version or None)
    zip_bytes = loader.export(agent_id, plugin_id, version or None)
    filename = f"{plugin_id}-{version or 'active'}.zip"
    return StreamingResponse(
        io.BytesIO(zip_bytes),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/tenant-plugins/{plugin_id}/logs",
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def plugin_logs(
    plugin_id: str,
    principal: CurrentPrincipal,
    agent_id: str = Query(""),
):
    _check_agent(agent_id, principal)
    loader.validate_path_params(agent_id, plugin_id)
    if not loader.plugin_exists(agent_id, plugin_id):
        raise ServiceError(f"包不存在：{plugin_id}", 404)
    return {"items": executor.get_logs(agent_id, plugin_id)}