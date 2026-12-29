from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import SessionDep, require_superuser
from app.api.routes.mcp import _dispatch, _rpc_error
from app.api.v1.deps import WorkstationKey
from app.core.errors import ServiceError
from app.mcp.models import McpToolCollection
from app.mcp.runtime import RequestActor, use_actor
from app.models.mcp_server import McpGroup
from app.services.api_keys import touch_last_used
from app.services.mcp_groups import authorized, authorized_knowledge_tools, available, summary

# 发布组当前只对超级管理员开放：发布即对外暴露工具，暂不按细粒度权限分权。
admin_groups = APIRouter(prefix="/mcp-groups", dependencies=[Depends(require_superuser)])
public_groups = APIRouter(tags=["MCP"])


class GroupInput(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    enabled: bool = False
    tool_ids: list[str] = Field(max_length=500)


def group_info(group):
    return dict(id=group.id, name=group.name, enabled=group.enabled, tool_ids=group.tool_ids)


@admin_groups.get("")
async def list_groups(session: SessionDep):
    from app.services.tool_tags import ToolTagService

    groups = await session.scalars(select(McpGroup).order_by(McpGroup.name))
    tags_map = await ToolTagService(session).list_map()
    return {
        "items": [group_info(g) for g in groups],
        "tools": [summary(t, tags_map.get(t.id, [])) for t in (await available(session)).values()],
    }


async def find_group(session, group_id):
    group = await session.get(McpGroup, group_id)
    if not group:
        raise ServiceError("分组不存在", 404)
    return group


async def save_group(session, group, payload):
    ids = list(dict.fromkeys(payload.tool_ids))
    if not payload.name.strip() or (payload.enabled and not ids):
        raise ServiceError("请填写组名并选择工具", 400)
    if set(ids) - set(group.tool_ids or []) - (await available(session)).keys():
        raise ServiceError("工具不可发布", 400)
    group.name = payload.name.strip()
    group.enabled = payload.enabled
    group.tool_ids = ids
    session.add(group)
    await session.commit()
    return group_info(group)


@admin_groups.post("")
async def create_group(session: SessionDep, payload: GroupInput):
    return await save_group(session, McpGroup(), payload)


@admin_groups.put("/{group_id}")
async def update_group(group_id: str, session: SessionDep, payload: GroupInput):
    return await save_group(session, await find_group(session, group_id), payload)


@admin_groups.delete("/{group_id}")
async def delete_group(group_id: str, session: SessionDep):
    await session.delete(await find_group(session, group_id))
    await session.commit()
    return {"ok": True}


@public_groups.get("/workstation/mcp-tools")
async def market(session: SessionDep, key: WorkstationKey, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "items": [
            {"id": g.id, "name": g.name, "tools": [summary(t) for t in tools]}
            for g, tools in await authorized(session, key)
        ]
    }


async def _run_rpc(
    request: Request,
    session: SessionDep,
    key,
    account_user,
    tools: list,
    server_name: str,
):
    if "x-oh-tools" in request.headers:
        if not key.workstation_enabled:
            raise ServiceError("workstation disabled", 403)
        selected = set(request.headers["x-oh-tools"].split(","))
        tools = [t for t in tools if t.id in selected]
    try:
        body = await request.json()
    except ValueError as exc:
        raise ServiceError("invalid JSON", 400) from exc
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
        return _rpc_error(None, -32600, "Invalid Request")
    if "id" not in body:
        return Response(status_code=202)
    params = body.get("params", {})
    if not isinstance(params, dict):
        return _rpc_error(body["id"], -32602, "Invalid params")
    collection = McpToolCollection(tools)
    actor = None
    if body["method"] == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in collection.ids or not isinstance(params.get("arguments", {}), dict):
            return _rpc_error(body["id"], -32602, "Tool unavailable or invalid arguments")
        if account_user is not None:
            user = account_user
        else:
            from app.services.end_user_ids import WORKSTATION_REF_PREFIX, ensure_external_user

            ref = WORKSTATION_REF_PREFIX + key.key_hash[:40]
            user, created = await ensure_external_user(
                session, api_key_id=key.id, external_user_id=ref, source="workstation"
            )
            if created:
                await session.commit()
        actor = RequestActor(user_id=user.id, api_key_id=key.id, source="mcp")
        args = params.setdefault("arguments", {})
        args.pop("user_id", None)
        if "user_id" in collection.get_definition(name).input_schema.get("properties", {}):
            args["user_id"] = user.id
    try:
        with use_actor(actor):
            result = await _dispatch(body, session, collection, server_name=server_name)
        if body["method"] == "initialize":
            version = params.get("protocolVersion")
            result["result"]["protocolVersion"] = (
                version if version in ("2025-03-26", "2025-06-18", "2025-11-25") else "2025-03-26"
            )
        if body["method"] == "tools/call":
            await session.commit()
        return result
    except Exception:
        await session.rollback()
        return _rpc_error(body["id"], -32603, "MCP request failed")


# Must be registered BEFORE /mcp/{group_id}, otherwise "knowledge" is taken as a group id.
@public_groups.post("/mcp/knowledge")
async def knowledge_rpc(request: Request, session: SessionDep):
    from app.api.v1.deps import resolve_workstation_request

    key, account_user = await resolve_workstation_request(request, session)
    tools = await authorized_knowledge_tools(session, key)
    if not tools:
        raise ServiceError("knowledge base unavailable", 403)
    await touch_last_used(key.id)
    return await _run_rpc(request, session, key, account_user, tools, "knowledge")


@public_groups.post("/mcp/{group_id}")
async def group_rpc(group_id: str, request: Request, session: SessionDep):
    from app.api.v1.deps import resolve_workstation_request

    key, account_user = await resolve_workstation_request(request, session)
    rows = await authorized(session, key, group_id)
    if not rows:
        raise ServiceError("MCP group unavailable", 403)
    await touch_last_used(key.id)
    group, tools = rows[0]
    return await _run_rpc(request, session, key, account_user, tools, group.name)
