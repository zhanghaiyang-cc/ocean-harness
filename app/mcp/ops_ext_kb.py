"""OH运营 MCP tools: knowledge ingestion confirm/embeddings and scheduled task admin views."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select

from app.mcp.envelope import tool_ok
from app.mcp.models import McpToolDefinition
from app.mcp.ops_common import (
    OpsArgumentError,
    _bool,
    _clamp,
    _int,
    _iso,
    _list_lines,
    _ops_handler,
    _str,
    ops_tool,
)
from app.mcp.runtime import require_session
from app.models.scheduled_task import ScheduledTask, ScheduledTaskResult

TOOL_IDS: tuple[str, ...] = (
    "ops_knowledge_embeddings_update",
    "ops_knowledge_file_confirm",
    "ops_scheduled_task_list",
    "ops_scheduled_task_result_list",
)


@_ops_handler
async def handle_knowledge_embeddings_update(args: dict[str, Any]) -> dict[str, Any]:
    from app.mcp import kb_tools
    from app.services import kb_jobs
    from app.services.knowledge import KnowledgeService

    session = require_session()
    kb_id = _str(args.get("kb_id"))
    if not kb_id:
        raise OpsArgumentError("kb_id 不能为空")
    primary = _str(args.get("primary_provider_key"))
    secondary = _str(args.get("secondary_provider_key"))
    base = await KnowledgeService(session).update_embeddings(
        kb_id,
        primary_provider_key=primary,
        secondary_provider_key=secondary,
    )
    await session.commit()
    if base.reindex_status == "processing":
        kb_jobs.schedule_reindex(kb_id)
    await kb_tools.refresh()
    result = {
        "id": base.id,
        "name": base.name,
        "embedding_provider_key": base.embedding_provider_key,
        "embedding_model_name": base.embedding_model_name,
        "embedding_modality": base.embedding_modality,
        "secondary_embedding_provider_key": base.secondary_embedding_provider_key,
        "secondary_embedding_model_name": base.secondary_embedding_model_name,
        "reindex_status": base.reindex_status,
    }
    return tool_ok(
        f"知识库 {base.name} 向量模型已更新：主 {base.embedding_provider_key or '未配置'}"
        + (f"，副 {base.secondary_embedding_provider_key}" if base.secondary_embedding_provider_key else "")
        + f"，重建状态 {base.reindex_status or 'idle'}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_knowledge_file_confirm(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import kb_jobs
    from app.services.knowledge import KnowledgeService

    session = require_session()
    kb_id = _str(args.get("kb_id"))
    file_id = _str(args.get("file_id"))
    raw_discard = args.get("discard")
    if not kb_id or not file_id:
        raise OpsArgumentError("kb_id 和 file_id 不能为空")
    if not isinstance(raw_discard, list) or not raw_discard:
        raise OpsArgumentError("discard 必须是非空数组（可取值 text / images）")
    discard = [str(item).strip() for item in raw_discard if str(item).strip()]
    row = await KnowledgeService(session).confirm_file(kb_id, file_id, discard=discard)
    await session.commit()
    kb_jobs.schedule_file(kb_id, file_id)
    result = {
        "id": row.id,
        "kb_id": row.kb_id,
        "file_name": row.file_name,
        "status": row.status,
        "stage": row.stage,
        "discard": discard,
    }
    return tool_ok(
        f"文件 {row.file_name} 已确认丢弃 {('/'.join(discard))}，当前状态 {row.status}/{row.stage}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_scheduled_task_list(args: dict[str, Any]) -> dict[str, Any]:
    session = require_session()
    filters: list[Any] = []
    for field in ("status", "task_type", "agent_id", "scenario_id", "end_user_id"):
        value = _str(args.get(field))
        if value:
            filters.append(getattr(ScheduledTask, field) == value)
    total = int(
        (
            await session.execute(
                select(func.count()).select_from(ScheduledTask).where(*filters)
            )
        ).scalar_one()
    )
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    rows = (
        await session.execute(
            select(ScheduledTask)
            .where(*filters)
            .order_by(ScheduledTask.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    items = [
        {
            "id": task.id,
            "name": task.name,
            "task_type": task.task_type,
            "instruction": task.instruction,
            "inspection_checks": list(task.inspection_checks_json or []),
            "end_user_id": task.end_user_id,
            "api_key_id": task.api_key_id,
            "agent_id": task.agent_id,
            "scenario_id": task.scenario_id,
            "repeat_type": task.repeat_type,
            "repeat_params": dict(task.repeat_params_json or {}),
            "timezone": task.timezone,
            "email_enabled": task.email_enabled,
            "email_to": task.email_to,
            "status": task.status,
            "next_run_at": _iso(task.next_run_at),
            "last_run_at": _iso(task.last_run_at),
            "version": task.version,
            "created_at": _iso(task.created_at),
        }
        for task in rows
    ]
    lines = _list_lines(
        f"定时任务共 {total} 个，返回 {len(items)} 个（offset={offset}）",
        items,
        lambda item: (
            f"- {item['name']}（{item['id']}，{item['task_type']}）：{item['status']}，"
            f"{item['repeat_type']}，下次 {item['next_run_at'] or '-'}，"
            f"用户 {item['end_user_id']}"
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {
            "items": items,
            "total": total,
            "returned": len(items),
            "offset": offset,
            "has_more": offset + len(items) < total,
        },
        usable=True,
    )


@_ops_handler
async def handle_scheduled_task_result_list(args: dict[str, Any]) -> dict[str, Any]:
    session = require_session()
    filters: list[Any] = []
    for field in ("status", "task_type", "task_id", "end_user_id"):
        value = _str(args.get(field))
        if value:
            filters.append(getattr(ScheduledTaskResult, field) == value)
    unread_only = _bool(args.get("unread_only"), False)
    if unread_only:
        filters.append(ScheduledTaskResult.read_at.is_(None))
    total = int(
        (
            await session.execute(
                select(func.count()).select_from(ScheduledTaskResult).where(*filters)
            )
        ).scalar_one()
    )
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    max_chars = _clamp(_int(args.get("max_result_chars"), 300), 40, 2000)
    rows = (
        await session.execute(
            select(ScheduledTaskResult)
            .where(*filters)
            .order_by(ScheduledTaskResult.created_at.desc(), ScheduledTaskResult.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    items = [
        {
            "id": row.id,
            "task_id": row.task_id,
            "task_name": row.task_name,
            "task_type": row.task_type,
            "status": row.status,
            "scheduled_for": _iso(row.scheduled_for),
            "started_at": _iso(row.started_at),
            "finished_at": _iso(row.finished_at),
            "result_text": (row.result_text or "")[:max_chars],
            "error": row.error,
            "email_status": row.email_status,
            "email_error": row.email_error,
            "read_at": _iso(row.read_at),
            "created_at": _iso(row.created_at),
        }
        for row in rows
    ]
    lines = _list_lines(
        f"定时任务执行结果共 {total} 条，返回 {len(items)} 条（offset={offset}）",
        items,
        lambda item: (
            f"- {item['task_name']}（{item['task_id']}）{item['status']} "
            f"@ {item['scheduled_for'] or item['created_at']}"
            + (f"：{item['result_text'][:120]}" if item["result_text"] else "")
            + (f" 错误：{item['error']}" if item["error"] else "")
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {
            "items": items,
            "total": total,
            "returned": len(items),
            "offset": offset,
            "has_more": offset + len(items) < total,
        },
        usable=True,
    )


NEW_OPS_TOOLS: tuple[McpToolDefinition, ...] = (
    ops_tool(
        "ops_knowledge_embeddings_update",
        "配置知识库向量模型",
        "为知识库设置主向量模型与可选副向量模型（provider_key）。主副必须一个是文本模型、"
        "一个是图片模型；多模态模型不需要副模型。切换后会清空索引并触发全部文件重建。",
        "OH运营：复用 KnowledgeService.update_embeddings 并刷新 KB 工具；写操作。",
        {
            "type": "object",
            "properties": {
                "kb_id": {"type": "string", "description": "知识库 ID"},
                "primary_provider_key": {"type": "string", "description": "主向量模型 provider_key"},
                "secondary_provider_key": {
                    "type": "string",
                    "description": "副向量模型 provider_key，可留空",
                },
            },
            "required": ["kb_id", "primary_provider_key"],
        },
        handle_knowledge_embeddings_update,
        read_only=False,
    ),
    ops_tool(
        "ops_knowledge_file_confirm",
        "确认知识库文件入库取舍",
        "当文件入库处于待确认（缺少文字或图片模态）时，指定放弃的内容（discard：text / images），"
        "确认后继续排队入库。",
        "OH运营：复用 KnowledgeService.confirm_file；写操作。",
        {
            "type": "object",
            "properties": {
                "kb_id": {"type": "string", "description": "知识库 ID"},
                "file_id": {"type": "string", "description": "文件 ID"},
                "discard": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["text", "images"]},
                    "description": "要放弃的内容模态",
                },
            },
            "required": ["kb_id", "file_id", "discard"],
        },
        handle_knowledge_file_confirm,
        read_only=False,
    ),
    ops_tool(
        "ops_scheduled_task_list",
        "定时任务列表",
        "按状态、类型、Agent、场景、终端用户分页查询定时任务，含调度规则、下次/上次执行时间、"
        "邮件配置与版本号。",
        "OH运营：查询 oh_scheduled_task，只读。",
        {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "enabled/paused/cancelled/expired"},
                "task_type": {"type": "string", "description": "agent/inspection"},
                "agent_id": {"type": "string"},
                "scenario_id": {"type": "string"},
                "end_user_id": {"type": "string", "description": "终端用户 ID"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_scheduled_task_list,
        read_only=True,
    ),
    ops_tool(
        "ops_scheduled_task_result_list",
        "定时任务执行结果列表",
        "按任务、状态、类型、终端用户和未读状态分页查询定时任务执行结果，含结果摘要与邮件状态。",
        "OH运营：查询 oh_scheduled_task_result，只读。",
        {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "定时任务 ID"},
                "status": {"type": "string", "description": "running/success/failed/skipped"},
                "task_type": {"type": "string", "description": "agent/inspection"},
                "end_user_id": {"type": "string"},
                "unread_only": {"type": "boolean", "description": "只看未读结果"},
                "max_result_chars": {
                    "type": "integer",
                    "description": "结果正文保留字符数，默认 300",
                },
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_scheduled_task_result_list,
        read_only=True,
    ),
)
