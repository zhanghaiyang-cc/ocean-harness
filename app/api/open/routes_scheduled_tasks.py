from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Path, Query, Request
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SessionDep
from app.api.open.deps import ApiKeyContext, get_api_key_context
from app.api.open.events import SseResponse, sse_frame
from app.api.open.schemas import (
    OpenScheduledTaskItem,
    OpenScheduledTaskPage,
    OpenScheduledTaskPatch,
    OpenScheduledTaskReadBatch,
    OpenScheduledTaskReadResponse,
    OpenScheduledTaskResultItem,
    OpenScheduledTaskResultPage,
)
from app.api.sse import HEARTBEAT, HEARTBEAT_FRAME
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.models.agent import Agent, AgentScenario
from app.models.base import utcnow
from app.models.end_user import EndUser
from app.models.scheduled_task import ScheduledTask, ScheduledTaskEvent, ScheduledTaskResult
from app.services import runtime, schedule_rules
from app.services.account_scope import find_request_user
from app.services.scheduled_events import publish, subscribe
from app.services.scheduled_tasks import TERMINAL_STATUSES, normalize_inspection_checks, recompute_schedule

router = APIRouter(tags=["定时任务"])
_OPENAPI = {"x-requires-agent": False, "x-requires-role": False}


async def _user(session: AsyncSession, ctx: ApiKeyContext, external_id: str) -> EndUser:
    user = await find_request_user(session, ctx, external_id.strip())
    if user is None:
        raise ServiceError("user not found", 404)
    return user


def _task_item(
    task: ScheduledTask,
    *,
    unread_count: int = 0,
    agent_name: str = "",
    scenario_name: str = "",
    creator_id: str = "",
) -> OpenScheduledTaskItem:
    return OpenScheduledTaskItem(
        id=task.id,
        name=task.name,
        task_type=task.task_type,
        instruction=task.instruction,
        inspection_checks=list(task.inspection_checks_json or []),
        agent_id=task.agent_id,
        agent_name=agent_name,
        scenario_id=task.scenario_id,
        scenario_name=scenario_name,
        creator_id=creator_id or task.creator_end_user_id,
        repeat_type=task.repeat_type,
        repeat_params=dict(task.repeat_params_json or {}),
        timezone=task.timezone,
        valid_until=task.valid_until,
        email_enabled=task.email_enabled,
        email_to=task.email_to,
        status=task.status,
        next_run_at=task.next_run_at,
        last_run_at=task.last_run_at,
        unread_count=unread_count,
        version=task.version,
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


def _result_item(result: ScheduledTaskResult) -> OpenScheduledTaskResultItem:
    return OpenScheduledTaskResultItem(
        id=result.id,
        task_id=result.task_id,
        scheduled_for=result.scheduled_for,
        task_name=result.task_name,
        task_type=result.task_type,
        instruction=result.instruction,
        inspection_checks=list(result.inspection_checks_json or []),
        agent_id=result.agent_id,
        agent_name=result.agent_name,
        scenario_id=result.scenario_id,
        scenario_name=result.scenario_name,
        status=result.status,
        started_at=result.started_at,
        finished_at=result.finished_at,
        model=result.model,
        trace_id=result.trace_id,
        route_trace=list(result.route_trace_json or []),
        result_text=result.result_text,
        structured_result=result.structured_result_json,
        error=result.error,
        email_status=result.email_status,
        email_error=result.email_error,
        email_audit_id=result.email_audit_id,
        read_at=result.read_at,
        created_at=result.created_at,
    )


async def _owned_task(session: AsyncSession, task_id: str, user: EndUser, ctx: ApiKeyContext) -> ScheduledTask:
    task = await session.get(ScheduledTask, task_id)
    if task is None or task.end_user_id != user.id or task.api_key_id != ctx.api_key_id:
        raise ServiceError("scheduled task not found", 404)
    return task


async def _task_view(session: AsyncSession, task: ScheduledTask) -> OpenScheduledTaskItem:
    agent = await session.get(Agent, task.agent_id)
    scenario = await session.get(AgentScenario, task.scenario_id)
    creator = await session.get(EndUser, task.creator_end_user_id)
    unread = await session.scalar(
        select(func.count(ScheduledTaskResult.id)).where(
            ScheduledTaskResult.task_id == task.id,
            ScheduledTaskResult.end_user_id == task.end_user_id,
            ScheduledTaskResult.read_at.is_(None),
        )
    )
    return _task_item(
        task,
        unread_count=unread or 0,
        agent_name=agent.name if agent else "",
        scenario_name=scenario.name if scenario else "",
        creator_id=(creator.external_ref or creator.id) if creator else "",
    )


@router.get(
    "/scheduled-tasks",
    response_model=OpenScheduledTaskPage,
    operation_id="openListScheduledTasks",
    summary="查询定时任务列表",
    description=(
        "返回指定业务用户当前的定时任务，按可执行优先排序。"
        "byType / byStatus 为该用户全量统计，unreadCount 为未读结果数。"
    ),
    openapi_extra=_OPENAPI,
)
async def list_tasks(
    userId: Annotated[str, Query(description="业务用户唯一标识")],
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    status: str = Query("", description="按任务状态过滤：enabled / paused / cancelled / expired"),
    taskType: str = Query("", description="按任务类型过滤：agent / inspection"),
    offset: int = Query(0, ge=0, description="分页偏移量"),
    limit: int = Query(20, ge=1, le=100, description="每页条数，最大 100"),
) -> OpenScheduledTaskPage:
    user = await _user(session, ctx, userId)
    owner = (ScheduledTask.end_user_id == user.id, ScheduledTask.api_key_id == ctx.api_key_id)
    filters = list(owner)
    if status:
        filters.append(ScheduledTask.status == status)
    if taskType:
        filters.append(ScheduledTask.task_type == taskType)
    total = await session.scalar(select(func.count(ScheduledTask.id)).where(*filters)) or 0
    rows = (
        (
            await session.execute(
                select(ScheduledTask)
                .where(*filters)
                .order_by(
                    case((ScheduledTask.status.in_(TERMINAL_STATUSES), 1), else_=0),
                    ScheduledTask.next_run_at.is_(None),
                    ScheduledTask.next_run_at.asc(),
                    ScheduledTask.id.asc(),
                )
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    type_counts = dict(
        (
            await session.execute(
                select(ScheduledTask.task_type, func.count(ScheduledTask.id))
                .where(*owner)
                .group_by(ScheduledTask.task_type)
            )
        ).all()
    )
    status_counts = dict(
        (
            await session.execute(
                select(ScheduledTask.status, func.count(ScheduledTask.id)).where(*owner).group_by(ScheduledTask.status)
            )
        ).all()
    )
    unread = await session.scalar(
        select(func.count(ScheduledTaskResult.id)).where(
            ScheduledTaskResult.end_user_id == user.id, ScheduledTaskResult.read_at.is_(None)
        )
    )
    items = []
    for task in rows:
        items.append(await _task_view(session, task))
    return OpenScheduledTaskPage(
        items=items,
        total=total,
        offset=offset,
        limit=limit,
        has_more=offset + len(rows) < total,
        unread_count=unread or 0,
        by_type={str(key): int(value) for key, value in type_counts.items()},
        by_status={str(key): int(value) for key, value in status_counts.items()},
    )


@router.get(
    "/scheduled-tasks/{taskId}",
    response_model=OpenScheduledTaskItem,
    operation_id="openGetScheduledTask",
    summary="查询单个定时任务",
    description="按 taskId 返回任务配置、调度状态与未读结果数。",
    openapi_extra=_OPENAPI,
)
async def get_task(
    taskId: Annotated[str, Path(description="定时任务 ID")],
    userId: Annotated[str, Query(description="业务用户唯一标识")],
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenScheduledTaskItem:
    user = await _user(session, ctx, userId)
    return await _task_view(session, await _owned_task(session, taskId, user, ctx))


@router.patch(
    "/scheduled-tasks/{taskId}",
    response_model=OpenScheduledTaskItem,
    operation_id="openPatchScheduledTask",
    summary="修改 / 暂停 / 恢复 / 取消定时任务",
    description=(
        "必须携带当前 version 做乐观锁，冲突返回 409。"
        "仅 paused 可恢复为 enabled，仅 enabled 可暂停；cancelled / expired 等终态任务不可修改。"
        "修改调度规则会重新计算 nextRunAt 并递增 version。"
    ),
    openapi_extra=_OPENAPI,
)
async def patch_task(
    taskId: Annotated[str, Path(description="定时任务 ID")],
    userId: Annotated[str, Query(description="业务用户唯一标识")],
    body: OpenScheduledTaskPatch,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenScheduledTaskItem:
    user = await _user(session, ctx, userId)
    task = (
        await session.execute(
            select(ScheduledTask)
            .where(
                ScheduledTask.id == taskId,
                ScheduledTask.end_user_id == user.id,
                ScheduledTask.api_key_id == ctx.api_key_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if task is None:
        raise ServiceError("scheduled task not found", 404)
    if body.version != task.version:
        raise ServiceError("task version conflict", 409)
    data = body.model_dump(exclude_unset=True, exclude={"version"}, by_alias=False)
    if task.status in TERMINAL_STATUSES:
        if body.status == "cancelled" and task.status == "cancelled" and not data.keys() - {"status"}:
            await session.commit()
            return await _task_view(session, task)
        raise ServiceError("terminal scheduled task cannot be modified", 409)
    new_status = data.get("status")
    if new_status == "enabled" and task.status != "paused":
        raise ServiceError("only a paused task can be resumed", 409)
    if new_status == "paused" and task.status != "enabled":
        raise ServiceError("only an enabled task can be paused", 409)
    if new_status == "cancelled" and task.status not in {"enabled", "paused"}:
        raise ServiceError("invalid task status transition", 409)
    if "name" in data:
        task.name = str(data["name"]).strip()
    if "instruction" in data:
        task.instruction = str(data["instruction"] or "").strip()
    if "inspection_checks" in data:
        if task.task_type != "inspection":
            raise ServiceError("inspectionChecks is only valid for inspection tasks", 400)
        checks, unsupported = normalize_inspection_checks(data["inspection_checks"])
        if unsupported or not checks:
            raise ServiceError(f"unsupported inspection checks: {', '.join(unsupported) or 'empty'}", 400)
        task.inspection_checks_json = checks
    schedule_changed = any(key in data for key in ("repeat_type", "repeat_params", "valid_until"))
    if "repeat_type" in data:
        task.repeat_type = data["repeat_type"]
    if "repeat_params" in data:
        task.repeat_params_json = schedule_rules.normalize_rule(task.repeat_type, data["repeat_params"], task.timezone)
    elif "repeat_type" in data:
        task.repeat_params_json = schedule_rules.normalize_rule(
            task.repeat_type, task.repeat_params_json, task.timezone
        )
    if "valid_until" in data:
        raw_until = data["valid_until"]
        task.valid_until = (
            schedule_rules.validate_valid_until(raw_until, utcnow(), task.timezone) if raw_until is not None else None
        )
    if "email_enabled" in data:
        task.email_enabled = bool(data["email_enabled"])
    if "email_to" in data:
        task.email_to = str(data["email_to"] or "").strip()
    if new_status:
        task.status = new_status
    if schedule_changed or new_status in {"enabled", "paused", "cancelled"}:
        recompute_schedule(task, utcnow())
    task.version += 1
    await session.commit()
    return await _task_view(session, task)


def _result_filters(user: EndUser, status: str, read: str, task_type: str) -> list[Any]:
    filters: list[Any] = [ScheduledTaskResult.end_user_id == user.id]
    if status:
        filters.append(ScheduledTaskResult.status == status)
    if read in {"read", "true"}:
        filters.append(ScheduledTaskResult.read_at.is_not(None))
    elif read in {"unread", "false"}:
        filters.append(ScheduledTaskResult.read_at.is_(None))
    if task_type:
        filters.append(ScheduledTaskResult.task_type == task_type)
    return filters


@router.get(
    "/scheduled-task-results",
    response_model=OpenScheduledTaskResultPage,
    operation_id="openListScheduledTaskResults",
    summary="查询定时任务执行结果列表",
    description=(
        "按用户查询执行记录，可按任务、状态、已读/未读、任务类型与计划时间范围过滤。"
        "byType / byStatus / byRead 为同条件全集统计。"
    ),
    openapi_extra=_OPENAPI,
)
async def list_results(
    userId: Annotated[str, Query(description="业务用户唯一标识")],
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    taskId: str = Query("", description="只查某个定时任务的结果"),
    status: str = Query("", description="按执行状态过滤：running / success / failed"),
    read: str = Query("", description="按已读状态过滤：read / unread"),
    taskType: str = Query("", description="按任务类型过滤：agent / inspection"),
    fromTime: datetime | None = Query(None, description="计划执行时间下限（含）"),
    toTime: datetime | None = Query(None, description="计划执行时间上限（不含）"),
    offset: int = Query(0, ge=0, description="分页偏移量"),
    limit: int = Query(20, ge=1, le=100, description="每页条数，最大 100"),
) -> OpenScheduledTaskResultPage:
    user = await _user(session, ctx, userId)
    if taskId:
        await _owned_task(session, taskId, user, ctx)
    filters = _result_filters(user, status, read, taskType)
    if taskId:
        filters.append(ScheduledTaskResult.task_id == taskId)
    if fromTime:
        filters.append(ScheduledTaskResult.scheduled_for >= schedule_rules.naive_utc(fromTime))
    if toTime:
        filters.append(ScheduledTaskResult.scheduled_for < schedule_rules.naive_utc(toTime))
    total = await session.scalar(select(func.count(ScheduledTaskResult.id)).where(*filters)) or 0
    rows = (
        (
            await session.execute(
                select(ScheduledTaskResult)
                .where(*filters)
                .order_by(ScheduledTaskResult.created_at.desc(), ScheduledTaskResult.id.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    base = [ScheduledTaskResult.end_user_id == user.id]
    if taskId:
        base.append(ScheduledTaskResult.task_id == taskId)
    type_rows = (
        await session.execute(
            select(ScheduledTaskResult.task_type, func.count(ScheduledTaskResult.id))
            .where(*base)
            .group_by(ScheduledTaskResult.task_type)
        )
    ).all()
    status_rows = (
        await session.execute(
            select(ScheduledTaskResult.status, func.count(ScheduledTaskResult.id))
            .where(*base)
            .group_by(ScheduledTaskResult.status)
        )
    ).all()
    read_rows = (
        await session.execute(
            select(ScheduledTaskResult.read_at.is_not(None), func.count(ScheduledTaskResult.id))
            .where(*base)
            .group_by(ScheduledTaskResult.read_at.is_not(None))
        )
    ).all()
    return OpenScheduledTaskResultPage(
        items=[_result_item(item) for item in rows],
        total=total,
        offset=offset,
        limit=limit,
        has_more=offset + len(rows) < total,
        by_type={str(key): int(value) for key, value in type_rows},
        by_status={str(key): int(value) for key, value in status_rows},
        by_read={"read" if key else "unread": int(value) for key, value in read_rows},
    )


@router.get(
    "/scheduled-task-results/{resultId}",
    response_model=OpenScheduledTaskResultItem,
    operation_id="openGetScheduledTaskResult",
    summary="查询单条执行结果",
    description="返回执行状态、结果正文、结构化结果、错误信息与邮件发送状态。",
    openapi_extra=_OPENAPI,
)
async def get_result(
    resultId: Annotated[str, Path(description="执行结果 ID")],
    userId: Annotated[str, Query(description="业务用户唯一标识")],
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenScheduledTaskResultItem:
    user = await _user(session, ctx, userId)
    result = await session.get(ScheduledTaskResult, resultId)
    if result is None or result.end_user_id != user.id:
        raise ServiceError("scheduled task result not found", 404)
    return _result_item(result)


async def _mark_results(
    session: AsyncSession, user: EndUser, ids: list[str]
) -> tuple[int, datetime | None, list[ScheduledTaskEvent]]:
    rows = (
        (
            await session.execute(
                select(ScheduledTaskResult).where(
                    ScheduledTaskResult.id.in_(ids), ScheduledTaskResult.end_user_id == user.id
                )
            )
        )
        .scalars()
        .all()
    )
    now = utcnow()
    events: list[ScheduledTaskEvent] = []
    for result in rows:
        if result.read_at is not None:
            continue
        result.read_at = now
        event = ScheduledTaskEvent(
            end_user_id=user.id,
            task_id=result.task_id,
            result_id=result.id,
            event_type="result_read",
        )
        session.add(event)
        events.append(event)
    await session.flush()
    return len(events), now, events


@router.post(
    "/scheduled-task-results/read",
    response_model=OpenScheduledTaskReadResponse,
    operation_id="openReadScheduledTaskResults",
    summary="批量标记执行结果已读",
    description="最多 200 条；已读的条目会被跳过，返回本次实际标记数量与时间。",
    openapi_extra=_OPENAPI,
)
async def read_results(
    userId: Annotated[str, Query(description="业务用户唯一标识")],
    body: OpenScheduledTaskReadBatch,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenScheduledTaskReadResponse:
    user = await _user(session, ctx, userId)
    marked, now, events = await _mark_results(session, user, list(dict.fromkeys(body.result_ids)))
    await session.commit()
    for event in events:
        publish(event)
    return OpenScheduledTaskReadResponse(marked=marked, read_at=now)


@router.post(
    "/scheduled-task-results/{resultId}/read",
    response_model=OpenScheduledTaskReadResponse,
    operation_id="openReadScheduledTaskResult",
    summary="标记单条执行结果已读",
    description="幂等：已读时 marked 返回 0，并原样返回原有 readAt。",
    openapi_extra=_OPENAPI,
)
async def read_result(
    resultId: Annotated[str, Path(description="执行结果 ID")],
    userId: Annotated[str, Query(description="业务用户唯一标识")],
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenScheduledTaskReadResponse:
    user = await _user(session, ctx, userId)
    result = await session.get(ScheduledTaskResult, resultId)
    if result is None or result.end_user_id != user.id:
        raise ServiceError("scheduled task result not found", 404)
    if result.read_at is not None:
        return OpenScheduledTaskReadResponse(result_id=result.id, marked=0, read_at=result.read_at)
    marked, now, events = await _mark_results(session, user, [result.id])
    await session.commit()
    for event in events:
        publish(event)
    return OpenScheduledTaskReadResponse(result_id=result.id, marked=marked, read_at=now)


async def _event_matches(event: ScheduledTaskEvent, read: str, task_type: str) -> ScheduledTaskResult | None:
    async with SessionLocal() as session:
        result = await session.get(ScheduledTaskResult, event.result_id)
        if result is None or result.end_user_id != event.end_user_id:
            return None
        if read in {"read", "true"} and result.read_at is None:
            return None
        if read in {"unread", "false"} and result.read_at is not None:
            return None
        if task_type and result.task_type != task_type:
            return None
        return result


def _event_frame(event: ScheduledTaskEvent, result: ScheduledTaskResult) -> str:
    return sse_frame(
        event.event_type,
        {
            "eventId": event.id,
            "taskId": event.task_id,
            "resultId": event.result_id,
            "taskType": result.task_type,
            "resultStatus": result.status,
            "readAt": result.read_at.isoformat() + "Z" if result.read_at else None,
            "createdAt": event.created_at.isoformat() + "Z",
        },
        event.id,
    )


@router.get(
    "/scheduled-task-events",
    operation_id="openStreamScheduledTaskEvents",
    summary="订阅定时任务结果事件（SSE）",
    description=(
        "SSE 长连接：先按 Last-Event-ID（或 after）重放历史事件，再推送实时事件。"
        "每个事件携带 eventId / taskId / resultId / 任务类型、结果状态与已读时间。"
    ),
    openapi_extra=_OPENAPI,
)
async def stream_task_events(
    request: Request,
    userId: Annotated[str, Query(description="业务用户唯一标识")],
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    after: int = Query(0, ge=0, description="从该事件序号之后开始推送"),
    read: str = Query("", description="按已读状态过滤：read / unread"),
    taskType: str = Query("", description="按任务类型过滤：agent / inspection"),
    last_event_id: Annotated[
        str | None, Header(alias="Last-Event-ID", description="断线重连时浏览器自动回传的序号")
    ] = None,
) -> SseResponse:
    if last_event_id and last_event_id.isdigit():
        after = max(after, int(last_event_id))
    async with SessionLocal() as session:
        user = await _user(session, ctx, userId)
        user_id = user.id

    async def source():
        # Subscribe before reading the replay log so the live/replay handoff has no gap.
        async with subscribe(user_id) as queue:
            sent: set[int] = set()
            async with SessionLocal() as session:
                events = (
                    (
                        await session.execute(
                            select(ScheduledTaskEvent)
                            .where(ScheduledTaskEvent.end_user_id == user_id, ScheduledTaskEvent.id > after)
                            .order_by(ScheduledTaskEvent.id)
                            .limit(1000)
                        )
                    )
                    .scalars()
                    .all()
                )
            for event in events:
                result = await _event_matches(event, read, taskType)
                if result is not None and event.id not in sent:
                    sent.add(event.id)
                    yield _event_frame(event, result)
            while not runtime.is_draining() and not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=settings.sse_heartbeat_seconds)
                except TimeoutError:
                    yield HEARTBEAT
                    continue
                if event.id <= after or event.id in sent:
                    continue
                result = await _event_matches(event, read, taskType)
                if result is not None:
                    sent.add(event.id)
                    yield _event_frame(event, result)

    async def frames():
        async for item in source():
            yield HEARTBEAT_FRAME if item is HEARTBEAT else item

    return SseResponse(
        frames(),
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
