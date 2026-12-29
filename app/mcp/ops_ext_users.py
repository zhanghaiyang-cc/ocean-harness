"""OH运营 MCP tools: end-user memory/accounts, sessions, trace scores, email audit."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, or_, select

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
from app.models.email_audit import EmailAudit
from app.models.end_user_account import EndUserAccount
from app.models.session import ChatSession
from app.models.trace_score import TraceScore

TOOL_IDS: tuple[str, ...] = (
    "ops_enduser_memory",
    "ops_enduser_memory_delete",
    "ops_account_list",
    "ops_account_set_status",
    "ops_session_bind_user",
    "ops_session_turn_trace",
    "ops_trace_score_list",
    "ops_trace_score_detail",
    "ops_email_audit_list",
    "ops_skill_set_active",
)


@_ops_handler
async def handle_enduser_memory(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.end_users import EndUserService
    from app.services.user_memory import (
        load_active_items,
        memory_info_items,
        render_items_text,
    )

    session = require_session()
    user_id = _str(args.get("end_user_id"))
    if not user_id:
        raise OpsArgumentError("end_user_id 不能为空")
    user = await EndUserService(session).get(user_id)
    scope = _str(args.get("scope"), "app") or "app"
    if scope not in {"app", "workstation"}:
        raise OpsArgumentError("scope 只能是 app 或 workstation")
    items = await load_active_items(session, user.id, scope=scope)
    profile_items = [
        {
            "id": item.id,
            "content": item.content,
            "category": item.category,
            "created_at": _iso(item.created_at),
            "updated_at": _iso(item.updated_at),
        }
        for item in items
    ]
    profile_text = render_items_text(items) or (
        user.workstation_profile if scope == "workstation" else user.profile
    ) or ""
    info_items = memory_info_items(user.basic_info)
    lines = [
        f"终端用户 {user.id} 记忆（scope={scope}）：画像条目 {len(profile_items)} 条",
        "基础信息："
        + ("；".join(f"{item['key']}={item['value']}" for item in info_items[:10]) or "-"),
    ]
    for item in profile_items[:20]:
        lines.append(f"- #{item['id']} [{item['category']}] {item['content']}")
    return tool_ok(
        "\n".join(lines),
        {
            "user_id": user.id,
            "scope": scope,
            "basic_info": user.basic_info or {},
            "basic_items": info_items,
            "profile_text": profile_text,
            "profile_items": profile_items,
        },
        usable=True,
    )


@_ops_handler
async def handle_enduser_memory_delete(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.end_users import EndUserService
    from app.services.user_memory import (
        clear_memory,
        delete_info_field,
        delete_profile_item,
    )

    session = require_session()
    user_id = _str(args.get("end_user_id"))
    action = _str(args.get("action"))
    if not user_id:
        raise OpsArgumentError("end_user_id 不能为空")
    if action not in {"info_field", "profile_item", "clear"}:
        raise OpsArgumentError("action 只能是 info_field / profile_item / clear")
    user = await EndUserService(session).get(user_id)
    if action == "info_field":
        field = _str(args.get("field"))
        if not field:
            raise OpsArgumentError("action=info_field 时必须提供 field")
        info, removed = delete_info_field(session, user, field, args.get("value"))
        await session.commit()
        return tool_ok(
            f"已删除用户 {user_id} 基础信息字段 {field}（移除 {len(removed)} 项）",
            {"user_id": user_id, "field": field, "removed": removed, "basic_info": info},
            usable=True,
        )
    if action == "profile_item":
        memory_id = _str(args.get("memory_id"))
        if not memory_id:
            raise OpsArgumentError("action=profile_item 时必须提供 memory_id")
        scope = _str(args.get("scope"), "app") or "app"
        deleted, profile_text = await delete_profile_item(
            session, user.id, memory_id, scope=scope
        )
        await session.commit()
        return tool_ok(
            f"用户 {user_id} 的画像条目 #{memory_id} {'已删除' if deleted else '此前已删除'}",
            {
                "user_id": user_id,
                "memory_id": memory_id,
                "deleted": deleted,
                "profile_text": profile_text,
            },
            usable=True,
        )
    scope = _str(args.get("scope"), "app") or "app"
    if scope not in {"app", "workstation"}:
        raise OpsArgumentError("scope 只能是 app 或 workstation")
    await clear_memory(session, user, scope=scope)
    await session.commit()
    return tool_ok(
        f"用户 {user_id} 的 {scope} 记忆已清空",
        {"user_id": user_id, "scope": scope, "cleared": True},
        usable=True,
    )


@_ops_handler
async def handle_account_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.models.base import utcnow
    from app.models.end_user_account import EndUserToken

    session = require_session()
    keyword = _str(args.get("keyword")).casefold()
    status_filter = _str(args.get("status"))
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    stmt = select(EndUserAccount).order_by(EndUserAccount.created_at.desc())
    if status_filter:
        stmt = stmt.where(EndUserAccount.status == status_filter)
    rows = list((await session.execute(stmt)).scalars().all())
    if keyword:
        rows = [
            row
            for row in rows
            if keyword in (row.nickname or "").casefold()
            or keyword in (row.email or "").casefold()
            or keyword in (row.phone or "").casefold()
            or keyword in row.user_id.casefold()
        ]
    total = len(rows)
    page = rows[offset : offset + limit]
    active_tokens = dict(
        (
            await session.execute(
                select(EndUserToken.user_id, func.count(EndUserToken.id))
                .where(EndUserToken.revoked_at.is_(None), EndUserToken.expires_at > utcnow())
                .group_by(EndUserToken.user_id)
            )
        ).all()
    )
    items = [
        {
            "user_id": row.user_id,
            "nickname": row.nickname,
            "email": row.email or "",
            "phone": row.phone or "",
            "status": row.status,
            "email_verified": row.email_verified_at is not None,
            "locked": bool(row.locked_until and row.locked_until > utcnow()),
            "active_token_count": int(active_tokens.get(row.user_id, 0)),
            "last_login_at": _iso(row.last_login_at),
            "created_at": _iso(row.created_at),
        }
        for row in page
    ]
    lines = _list_lines(
        f"终端用户账号共 {total} 个，返回 {len(items)} 个（offset={offset}）",
        items,
        lambda item: (
            f"- {item['nickname'] or item['user_id']}（{item['user_id']}）："
            f"{item['email'] or '-'}，{item['status']}"
            f"{'，已锁定' if item['locked'] else ''}，"
            f"活跃登录 {item['active_token_count']}，最近登录 {item['last_login_at'] or '-'}"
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
async def handle_account_set_status(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import end_user_accounts as accounts

    session = require_session()
    user_id = _str(args.get("user_id"))
    status = _str(args.get("status"))
    if not user_id:
        raise OpsArgumentError("user_id 不能为空")
    if status not in {"active", "disabled"}:
        raise OpsArgumentError("status 只能是 active 或 disabled")
    account = await accounts.get_account(session, user_id)
    if account is None:
        raise OpsArgumentError("账号不存在")
    account.status = status
    revoked = 0
    if status == "disabled":
        from sqlalchemy import update

        from app.models.base import utcnow
        from app.models.end_user_account import EndUserToken

        result = await session.execute(
            update(EndUserToken)
            .where(EndUserToken.user_id == user_id, EndUserToken.revoked_at.is_(None))
            .values(revoked_at=utcnow())
        )
        revoked = int(result.rowcount or 0)
    await session.commit()
    result = {
        "user_id": account.user_id,
        "nickname": account.nickname,
        "email": account.email or "",
        "status": account.status,
        "revoked_tokens": revoked,
    }
    return tool_ok(
        f"账号 {account.nickname or user_id} 已{('启用' if status == 'active' else '停用')}"
        + (f"，吊销登录 token {revoked} 个" if revoked else ""),
        result,
        usable=True,
    )


@_ops_handler
async def handle_session_bind_user(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.end_users import EndUserService
    from app.services.sessions import SessionRepository

    session = require_session()
    session_id = _str(args.get("session_id"))
    user_id = _str(args.get("user_id"))
    if not session_id or not user_id:
        raise OpsArgumentError("session_id 和 user_id 不能为空")
    chat_session = await session.get(ChatSession, session_id)
    if chat_session is None:
        raise OpsArgumentError("会话不存在")
    end_user_service = EndUserService(session)
    end_user = await end_user_service.get(user_id)
    if chat_session.user_id and chat_session.user_id != end_user.id:
        raise OpsArgumentError("会话已绑定其他用户，无法改绑")
    chat_session.user_id = end_user.id
    await end_user_service.record_agent_usage(end_user.id, chat_session.agent_id)
    await session.commit()
    repo = SessionRepository(session)
    result = {
        "session_id": chat_session.id,
        "user_id": chat_session.user_id,
        "agent_id": chat_session.agent_id,
        "scenario_id": chat_session.scenario_id or "",
        "message_count": await repo.message_count(chat_session.id),
    }
    return tool_ok(
        f"会话 {session_id} 已绑定到终端用户 {user_id}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_session_turn_trace(args: dict[str, Any]) -> dict[str, Any]:
    from app.core import langfuse
    from app.models.session import PipelineRun
    from app.services import session_turns
    from app.services.chat_trace import overlay_route_trace

    session = require_session()
    session_id = _str(args.get("session_id"))
    turn_index = _int(args.get("turn_index"), -1)
    if not session_id:
        raise OpsArgumentError("session_id 不能为空")
    if turn_index < 0:
        raise OpsArgumentError("turn_index 不能为空")
    chat_session = await session.get(ChatSession, session_id)
    if chat_session is None:
        raise OpsArgumentError("会话不存在")
    turn = await session_turns.get_turn(session, chat_session, turn_index)
    if turn is None:
        raise OpsArgumentError("轮次不存在")
    trace_id = turn.get("trace_id") or ""
    if not trace_id:
        raise OpsArgumentError("该轮次没有 trace 数据")
    client = langfuse.get_client()
    if client is None:
        raise OpsArgumentError("未配置 Langfuse")
    try:
        data = await client.read_trace(trace_id)
    except langfuse.LangfuseNotFound as exc:
        raise OpsArgumentError("Langfuse 中找不到该 trace") from exc
    except langfuse.LangfuseError as exc:
        raise OpsArgumentError(str(exc)) from exc
    raw_observations = list(data.get("observations") or [])
    route_trace = (
        await session.execute(
            select(PipelineRun.route_trace).where(PipelineRun.trace_id == trace_id)
        )
    ).scalar_one_or_none()
    overlay_route_trace(
        raw_observations, route_trace if isinstance(route_trace, list) else []
    )
    max_chars = _clamp(_int(args.get("max_chars"), 300), 80, 2000)
    limit = _clamp(_int(args.get("limit"), 50), 1, 200)
    observations = []
    for item in raw_observations[:limit]:
        usage = item.get("usage") or {}
        observations.append(
            {
                "id": item.get("id", ""),
                "name": item.get("name", ""),
                "type": item.get("type", ""),
                "level": item.get("level", "DEFAULT"),
                "latency_ms": int(item.get("latency_ms") or 0),
                "model": item.get("model", ""),
                "tokens": int(sum(int(value or 0) for value in usage.values())),
                "status_message": item.get("status_message", ""),
                "input": str(item.get("input") or "")[:max_chars],
                "output": str(item.get("output") or "")[:max_chars],
            }
        )
    result = {
        "session_id": session_id,
        "turn_index": turn_index,
        "trace_id": trace_id,
        "name": data.get("name", ""),
        "latency_ms": data.get("latency_ms") or 0,
        "total_observations": len(raw_observations),
        "observations": observations,
    }
    lines = [
        f"会话 {session_id} 第 {turn_index} 轮 Trace {trace_id}：{result['name']}，"
        f"{result['latency_ms']}ms，观察 {len(raw_observations)} 个",
    ]
    for item in observations[:10]:
        lines.append(
            f"- {item['name']}（{item['type']}/{item['level']}）"
            f"{item['latency_ms']}ms，Token {item['tokens']}"
        )
    return tool_ok("\n".join(lines), result, usable=True)


@_ops_handler
async def handle_trace_score_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.core.timeutils import local_day_bounds
    from app.services.usage_stats import parse_range

    session = require_session()
    rng = parse_range(_str(args.get("start")), _str(args.get("end")))
    lower, upper = local_day_bounds(rng.start, rng.end, rng.tz)
    filters: list[Any] = [TraceScore.created_at >= lower, TraceScore.created_at < upper]
    for field, column in (
        ("agent_id", TraceScore.agent_id),
        ("scenario_id", TraceScore.scenario_id),
        ("session_id", TraceScore.session_id),
        ("status", TraceScore.status),
    ):
        value = _str(args.get(field))
        if value:
            filters.append(column == value)
    if args.get("min_score") is not None:
        filters.append(TraceScore.score >= _int(args.get("min_score"), 0))
    if args.get("max_score") is not None:
        filters.append(TraceScore.score <= _int(args.get("max_score"), 100))
    keyword = _str(args.get("keyword"))
    if keyword:
        pattern = f"%{keyword}%"
        filters.append(
            or_(
                TraceScore.trace_id.like(pattern),
                TraceScore.entry_summary.like(pattern),
            )
        )
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    total = int(
        (
            await session.execute(
                select(func.count()).select_from(TraceScore).where(*filters)
            )
        ).scalar_one()
    )
    rows = (
        await session.execute(
            select(TraceScore)
            .where(*filters)
            .order_by(TraceScore.created_at.desc(), TraceScore.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    items = [
        {
            "id": row.id,
            "trace_id": row.trace_id,
            "session_id": row.session_id,
            "agent_id": row.agent_id,
            "scenario_id": row.scenario_id,
            "status": row.status,
            "score": row.score,
            "duration_ms": row.duration_ms,
            "entry_summary": row.entry_summary,
            "created_at": _iso(row.created_at),
        }
        for row in rows
    ]
    lines = _list_lines(
        f"Trace 评分记录共 {total} 条，返回 {len(items)} 条（offset={offset}）",
        items,
        lambda item: (
            f"- #{item['id']} {item['score']} 分 {item['status']} "
            f"{item['duration_ms']}ms @ 会话 {item['session_id']}"
            + (f"：{item['entry_summary']}" if item["entry_summary"] else "")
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
async def handle_trace_score_detail(args: dict[str, Any]) -> dict[str, Any]:
    session = require_session()
    score_id = _int(args.get("score_id"), 0)
    if not score_id:
        raise OpsArgumentError("score_id 不能为空")
    row = await session.get(TraceScore, score_id)
    if row is None:
        raise OpsArgumentError("Trace 评分记录不存在")
    result = {
        "id": row.id,
        "trace_id": row.trace_id,
        "request_id": row.request_id,
        "session_id": row.session_id,
        "agent_id": row.agent_id,
        "scenario_id": row.scenario_id,
        "pipeline": row.pipeline,
        "status": row.status,
        "score": row.score,
        "outcome_score": row.outcome_score,
        "retry_score": row.retry_score,
        "latency_score": row.latency_score,
        "review_score": row.review_score,
        "replan_count": row.replan_count,
        "step_total": row.step_total,
        "step_success": row.step_success,
        "step_failed": row.step_failed,
        "duration_ms": row.duration_ms,
        "entry_summary": row.entry_summary,
        "failed_step_ids": list(row.failed_step_ids or []),
        "reviewer_verdict": row.reviewer_verdict or {},
        "replan_history": list(row.replan_history or []),
        "created_at": _iso(row.created_at),
    }
    return tool_ok(
        f"Trace 评分 #{row.id}：{row.score} 分（结果 {row.outcome_score} / 重试 {row.retry_score} / "
        f"延迟 {row.latency_score} / 审查 {row.review_score}），"
        f"步骤 {row.step_success}/{row.step_total}，耗时 {row.duration_ms}ms",
        result,
        usable=True,
    )


@_ops_handler
async def handle_email_audit_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.core.timeutils import local_day_bounds
    from app.services.usage_stats import parse_range

    session = require_session()
    rng = parse_range(_str(args.get("start")), _str(args.get("end")))
    lower, upper = local_day_bounds(rng.start, rng.end, rng.tz)
    filters: list[Any] = [EmailAudit.created_at >= lower, EmailAudit.created_at < upper]
    for field in ("status", "template_id", "source"):
        value = _str(args.get(field))
        if value:
            filters.append(getattr(EmailAudit, field) == value)
    keyword = _str(args.get("keyword"))
    if keyword:
        pattern = f"%{keyword}%"
        filters.append(
            or_(
                EmailAudit.recipient.like(pattern),
                EmailAudit.subject.like(pattern),
            )
        )
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    total = int(
        (
            await session.execute(
                select(func.count()).select_from(EmailAudit).where(*filters)
            )
        ).scalar_one()
    )
    rows = (
        await session.execute(
            select(EmailAudit)
            .where(*filters)
            .order_by(EmailAudit.created_at.desc(), EmailAudit.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    items = [
        {
            "id": row.id,
            "recipient": row.recipient,
            "subject": row.subject,
            "template_id": row.template_id or "",
            "source": row.source,
            "status": row.status,
            "error": row.error or "",
            "created_at": _iso(row.created_at),
            "sent_at": _iso(row.sent_at),
        }
        for row in rows
    ]
    lines = _list_lines(
        f"邮件审计共 {total} 条，返回 {len(items)} 条（offset={offset}）",
        items,
        lambda item: (
            f"- #{item['id']} [{item['status']}] {item['recipient']}：{item['subject']}"
            f"（{item['template_id'] or item['source']}，{item['created_at']}）"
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


@_ops_handler
async def handle_skill_set_active(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import skill_packages
    from app.services.skills import SkillService

    session = require_session()
    skill_id = _str(args.get("skill_id"))
    if not skill_id:
        raise OpsArgumentError("skill_id 不能为空")
    is_active = _bool(args.get("is_active"), True)
    service = SkillService(session)
    if is_active:
        skill = await service.update(skill_id, {"is_active": True})
    else:
        skill = await service.deactivate(skill_id)
        skill_packages.clear_task(skill_id)
    await session.commit()
    result = {
        "id": skill.id,
        "name": skill.name,
        "display_name": skill.display_name or "",
        "slug": skill.slug or "",
        "version": skill.version,
        "status": skill.status,
        "is_active": skill.is_active,
    }
    return tool_ok(
        f"技能 {skill.display_name or skill.name} 已{'启用' if skill.is_active else '停用'}",
        result,
        usable=True,
    )


NEW_OPS_TOOLS: tuple[McpToolDefinition, ...] = (
    ops_tool(
        "ops_enduser_memory",
        "查看终端用户完整记忆",
        "查看终端用户的基础信息与画像条目，scope 可选 app（App 端画像）或 workstation（工作台记忆）。",
        "OH运营：复用 user_memory 条目，只读；可用于核对自动抽取与手工修改结果。",
        {
            "type": "object",
            "properties": {
                "end_user_id": {"type": "string", "description": "终端用户 ID"},
                "scope": {
                    "type": "string",
                    "enum": ["app", "workstation"],
                    "description": "记忆作用域，默认 app",
                },
            },
            "required": ["end_user_id"],
        },
        handle_enduser_memory,
        read_only=True,
    ),
    ops_tool(
        "ops_enduser_memory_delete",
        "修正或清空终端用户记忆",
        "对单个终端用户执行记忆纠正：action=info_field 删除基础信息字段（可带 value 只删列表某一项）；"
        "action=profile_item 按 memory_id 删除一条画像；action=clear 清空指定 scope 全部记忆。",
        "OH运营：危险度可控的纠正写操作；复用 user_memory 删除逻辑。",
        {
            "type": "object",
            "properties": {
                "end_user_id": {"type": "string", "description": "终端用户 ID"},
                "action": {
                    "type": "string",
                    "enum": ["info_field", "profile_item", "clear"],
                    "description": "清理动作",
                },
                "field": {"type": "string", "description": "action=info_field 时的字段名"},
                "value": {
                    "type": "string",
                    "description": "action=info_field 时可选：只删除列表中的某个值",
                },
                "memory_id": {"type": "string", "description": "action=profile_item 时必填"},
                "scope": {
                    "type": "string",
                    "enum": ["app", "workstation"],
                    "description": "profile_item/clear 时的作用域，默认 app",
                },
            },
            "required": ["end_user_id", "action"],
        },
        handle_enduser_memory_delete,
        read_only=False,
    ),
    ops_tool(
        "ops_account_list",
        "终端用户账号列表",
        "查询 App/工作站登录账号：昵称、邮箱、状态、是否锁定、活跃登录 token 数和最近登录时间。",
        "OH运营：查询 EndUserAccount/EndUserToken，只读，不返回密码哈希。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "按昵称/邮箱/手机/用户 ID 搜索"},
                "status": {
                    "type": "string",
                    "enum": ["active", "disabled"],
                    "description": "按账号状态过滤",
                },
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_account_list,
        read_only=True,
    ),
    ops_tool(
        "ops_account_set_status",
        "启用或停用终端用户账号",
        "按 user_id 把终端用户账号设为 active 或 disabled；停用会同时吊销该账号全部未过期登录 token。",
        "OH运营：写操作，影响用户登录能力。",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "终端用户 ID"},
                "status": {
                    "type": "string",
                    "enum": ["active", "disabled"],
                    "description": "目标状态",
                },
            },
            "required": ["user_id", "status"],
        },
        handle_account_set_status,
        read_only=False,
    ),
    ops_tool(
        "ops_session_bind_user",
        "将会话绑定到终端用户",
        "把未绑定用户（或已绑定同一用户）的会话绑定到指定终端用户，并记录用户与 Agent 的使用关系。",
        "OH运营：写操作；会话已绑定其他用户时拒绝。",
        {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "会话 ID"},
                "user_id": {"type": "string", "description": "终端用户 ID"},
            },
            "required": ["session_id", "user_id"],
        },
        handle_session_bind_user,
        read_only=False,
    ),
    ops_tool(
        "ops_session_turn_trace",
        "会话指定轮次 Trace 链路",
        "按 session_id + turn_index 查看该轮次的 Langfuse 链路观察（含路由覆盖），"
        "返回耗时、Token、异常与输入/输出摘要。",
        "OH运营：深度排障入口；只读，依赖 Langfuse 配置。",
        {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "会话 ID"},
                "turn_index": {"type": "integer", "description": "轮次序号"},
                "limit": {"type": "integer", "description": "最多返回观察数，默认 50"},
                "max_chars": {"type": "integer", "description": "输入/输出保留字符数，默认 300"},
            },
            "required": ["session_id", "turn_index"],
        },
        handle_session_turn_trace,
        read_only=True,
    ),
    ops_tool(
        "ops_trace_score_list",
        "Trace 评分明细列表",
        "按时间区间、状态、Agent、场景、会话、分数区间和关键词分页查询 Trace 评分记录。",
        "OH运营：查询 oh_trace_score，只读；与 ops_trace_score_summary 配套使用。",
        {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD"},
                "status": {"type": "string"},
                "agent_id": {"type": "string"},
                "scenario_id": {"type": "string"},
                "session_id": {"type": "string"},
                "min_score": {"type": "integer"},
                "max_score": {"type": "integer"},
                "keyword": {"type": "string", "description": "按 trace_id / 进入原因搜索"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_trace_score_list,
        read_only=True,
    ),
    ops_tool(
        "ops_trace_score_detail",
        "Trace 评分明细详情",
        "按 score_id 查看单条 Trace 评分的各维度得分、步骤统计、失败步骤、审查结论和重规划历史。",
        "OH运营：查询 oh_trace_score，只读。",
        {
            "type": "object",
            "properties": {
                "score_id": {"type": "integer", "description": "评分记录 ID"},
            },
            "required": ["score_id"],
        },
        handle_trace_score_detail,
        read_only=True,
    ),
    ops_tool(
        "ops_email_audit_list",
        "邮件发送审计记录",
        "按时间区间、状态、模板、来源和收件人/主题关键词分页查询邮件发送审计记录，"
        "用于排查预警、定时任务、抢票等邮件是否发出。",
        "OH运营：查询 oh_email_audit，只读。",
        {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD"},
                "status": {
                    "type": "string",
                    "enum": ["pending", "success", "failed", "skipped"],
                },
                "template_id": {"type": "string", "description": "如 budget_alert / scheduled_task_result"},
                "source": {"type": "string", "enum": ["system", "manual"]},
                "keyword": {"type": "string", "description": "按收件人或主题搜索"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_email_audit_list,
        read_only=True,
    ),
    ops_tool(
        "ops_skill_set_active",
        "启用或停用技能",
        "按 skill_id 启用或停用技能；停用会同步清理进行中的技能包校验任务。",
        "OH运营：复用 SkillService；写操作，不执行物理删除。",
        {
            "type": "object",
            "properties": {
                "skill_id": {"type": "string", "description": "技能 ID"},
                "is_active": {"type": "boolean", "description": "true 启用 / false 停用"},
            },
            "required": ["skill_id"],
        },
        handle_skill_set_active,
        read_only=False,
    ),
)
