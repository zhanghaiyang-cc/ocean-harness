from __future__ import annotations

from fastapi import APIRouter, Response

from app.api.deps import SessionDep
from app.api.v1.deps import WorkstationKey, WorkstationUser
from app.api.v1.schemas import (
    WorkstationConfigIn,
    WorkstationConfigOut,
    WorkstationConfigSaved,
)
from app.services import workstation_config as config_service

router = APIRouter(tags=["Workstation Config"])


@router.get(
    "/workstation/config",
    response_model=WorkstationConfigOut,
    operation_id="workstationGetConfig",
    summary="工作台：拉取用户配置快照",
    description=(
        "返回当前工作台账号的配置快照（插件收藏、定时任务定义、市场技能、"
        "启用的 MCP 工具与知识库）。没有记录时返回空快照。"
    ),
)
async def get_workstation_config(
    session: SessionDep,
    key: WorkstationKey,
    user: WorkstationUser,
    response: Response,
) -> WorkstationConfigOut:
    response.headers["Cache-Control"] = "private, no-store"
    row = await config_service.get_config(session, user.id)
    if row is None:
        return WorkstationConfigOut()
    return WorkstationConfigOut(
        revision=row.revision,
        schema_version=row.schema_version,
        config=row.config,
        updated_at=row.updated_at,
    )


@router.put(
    "/workstation/config",
    response_model=WorkstationConfigSaved,
    operation_id="workstationPutConfig",
    summary="工作台：上报用户配置快照",
    description=(
        "整包上报配置快照。baseRevision 必须等于服务端当前版本（首次写入为 0），"
        "否则返回 409；schemaVersion 低于服务端已保存版本也返回 409。"
    ),
)
async def put_workstation_config(
    body: WorkstationConfigIn,
    session: SessionDep,
    key: WorkstationKey,
    user: WorkstationUser,
) -> WorkstationConfigSaved:
    row = await config_service.save_config(
        session,
        user_id=user.id,
        api_key_id=key.id,
        base_revision=body.base_revision,
        schema_version=body.schema_version,
        config=body.config,
        device_id=body.device_id,
        device_name=body.device_name,
        client_version=body.client_version,
    )
    return WorkstationConfigSaved(
        revision=row.revision,
        schema_version=row.schema_version,
        updated_at=row.updated_at,
    )
