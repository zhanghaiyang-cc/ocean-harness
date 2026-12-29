from __future__ import annotations

from typing import Any

from app.core.errors import ServiceError
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import (
    EXECUTION_MODE_SCHEDULED_TASK,
    RESULT_NOTIFY_APP,
    McpToolDefinition,
)
from app.mcp.runtime import current_actor, require_session
from app.services.scheduled_tasks import INSPECTION_TYPES, confirm_draft, create_draft


def _trusted_context(*, creating: bool = False):
    actor = current_actor()
    if (
        actor is None
        or actor.execution_mode != "chat"
        or not all((actor.user_id, actor.api_key_id, actor.agent_id, actor.scenario_id, actor.session_id))
    ):
        raise ServiceError("定时任务工具需要完整的可信用户会话上下文", 403)
    if creating and actor.message_id is None:
        raise ServiceError("创建确认缺少当前用户消息标识", 409)
    return actor


def _explain_preview_failure(result: dict[str, Any]) -> str:
    status = str(result.get("status") or "")
    missing = [str(item) for item in result.get("missing") or []]
    unsupported = [str(item) for item in result.get("unsupported") or []]
    if status == "needs_confirmation" and not (missing or unsupported):
        return "定时任务预览未生成：没有可用的执行时间。"
    parts = ["定时任务预览未生成，请不要把它当作已生成草稿。"]
    if unsupported:
        labels = "、".join(unsupported)
        supported = "、".join(INSPECTION_TYPES.values())
        parts.append(
            f"不支持的巡检项：{labels}。"
            f"当前仅支持：{supported}（{'/'.join(INSPECTION_TYPES)}）。"
        )
    if missing:
        parts.append(f"缺少或无效的字段：{'、'.join(missing)}。")
    parts.append("请按支持的项重写后再预览。")
    return "".join(parts)


async def preview(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = dict(arguments or {})
    # Identity supplied by a model is deliberately ignored, never trusted.
    try:
        actor = _trusted_context()
        result = await create_draft(
            require_session(),
            end_user_id=actor.user_id,
            api_key_id=actor.api_key_id,
            agent_id=actor.agent_id,
            scenario_id=actor.scenario_id,
            source_session_id=actor.session_id,
            created_message_id=actor.message_id,
            args=args,
        )
        if not result.get("draftId") or result.get("status") != "awaiting_confirmation":
            return tool_error(_explain_preview_failure(result), result)
        channels = "App 站内通知"
        if result.get("email_enabled"):
            channels = "App 站内通知 + 邮件（" + (result.get("email_to") or "账号资料邮箱") + "）"
        return tool_ok(
            f"定时任务预览已生成，请向用户展示并等待明确确认。"
            f"任务执行完成后结果会通过{channels}送达。",
            result,
        )
    except (ServiceError, ValueError) as exc:
        return tool_error(str(exc), {"status": "rejected"})


async def create(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    try:
        actor = _trusted_context(creating=True)
        task = await confirm_draft(
            require_session(),
            draft_id=str(args.get("draftId") or ""),
            supplied_hash=str(args.get("payloadHash") or ""),
            end_user_id=actor.user_id,
            api_key_id=actor.api_key_id,
            agent_id=actor.agent_id,
            scenario_id=actor.scenario_id,
            source_session_id=actor.session_id,
            current_message_id=actor.message_id,
            current_user_message=actor.user_message,
        )
        return tool_ok(
            "定时任务已创建。",
            {
                "status": "created",
                "taskId": task.id,
                "name": task.name,
                "nextRunAt": task.next_run_at.isoformat() + "Z" if task.next_run_at else None,
                "taskStatus": task.status,
            },
        )
    except (ServiceError, ValueError) as exc:
        status = exc.status_code if isinstance(exc, ServiceError) else 400
        return tool_error(str(exc), {"status": "rejected", "httpStatus": status})


SCHEDULED_TASK_PREVIEW = McpToolDefinition(
    id="scheduled_task_preview",
    title="定时任务预览",
    description=(
        "把自然语言任务和已解析的规则生成待确认草稿。必须先调用本工具并把完整预览展示给用户；"
        "巡检任务只支持 memory/load/disk/systemd 四类检查，其他项会被拒绝并如实报错，不得猜测。"
        "App 会在任务完成后推送结果通知；用户若还要邮件通知，再填 email_enabled/email_to。"
    ),
    remark="只生成短时草稿，不创建正式任务；身份由可信会话注入。",
    input_schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "description": {"type": "string", "description": "用户的自然语言任务描述"},
            "name": {"type": "string"},
            "task_type": {"type": "string", "enum": ["agent", "inspection"]},
            "instruction": {"type": "string"},
            "inspection_checks": {
                "type": "array",
                "description": "巡检项，仅 inspection 使用，取值见下",
                "items": {
                    "enum": ["memory", "load", "disk", "systemd"],
                },
            },
            "repeat_type": {
                "type": "string",
                "enum": ["interval", "once", "daily", "weekly", "monthly", "yearly"],
            },
            "repeat_params": {"type": "object"},
            "timezone": {"type": "string", "default": "Asia/Shanghai"},
            "valid_until": {"type": ["string", "null"]},
            "email_enabled": {
                "type": "boolean",
                "default": False,
                "description": "用户明确要求额外邮件通知时设为 true；App 结果通知不受此开关影响。",
            },
            "email_to": {"type": "string", "description": "邮件收件地址，留空则用账号资料邮箱。"},
        },
        "required": ["description", "task_type", "repeat_type", "repeat_params"],
    },
    output_schema={"type": "object"},
    handler=preview,
    read_only=False,
    result_notify=RESULT_NOTIFY_APP,
    forbidden_in_modes=(EXECUTION_MODE_SCHEDULED_TASK,),
)

SCHEDULED_TASK_CREATE = McpToolDefinition(
    id="scheduled_task_create",
    title="确认创建定时任务",
    description=(
        "消费 scheduled_task_preview 返回的草稿。只能在预览之后的用户消息轮次使用，且当前用户原文"
        "必须明确为“确认创建”；不要根据 confirmed=true 或模型推断代替用户确认。"
    ),
    remark="仅接收草稿 ID 和哈希；归属、Agent、场景和调度均取自服务端草稿。",
    input_schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "draftId": {"type": "string", "minLength": 1},
            "payloadHash": {"type": "string", "minLength": 64, "maxLength": 64},
        },
        "required": ["draftId", "payloadHash"],
    },
    output_schema={"type": "object"},
    handler=create,
    read_only=False,
    forbidden_in_modes=(EXECUTION_MODE_SCHEDULED_TASK,),
)

SCHEDULED_TASK_TOOLS = (SCHEDULED_TASK_PREVIEW, SCHEDULED_TASK_CREATE)
