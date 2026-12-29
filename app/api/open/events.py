from __future__ import annotations

import json
from typing import Any

from fastapi.responses import StreamingResponse
from pydantic.alias_generators import to_camel


class SseResponse(StreamingResponse):
    media_type = "text/event-stream"


def camelize(value: Any) -> Any:
    if isinstance(value, dict):
        return {to_camel(str(key)): camelize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [camelize(item) for item in value]
    return value


def public_event(event: str, data: dict[str, Any]) -> dict[str, Any] | None:
    """Map internal snake_case events to the public camelCase contract."""
    if event == "status":
        return {
            "stage": data.get("stage", ""),
            "message": data.get("message", ""),
            "sessionId": data.get("session_id", ""),
            "role": data.get("scenario", ""),
        }
    if event == "delta":
        return {
            "text": data.get("text", ""),
            "segmentId": data.get("segment_id", ""),
            "intentType": data.get("intent_type", ""),
            "index": data.get("index", 0),
        }
    if event == "message":
        return {
            "sessionId": data.get("session_id", ""),
            "content": data.get("content", ""),
            "segmentId": data.get("segment_id", ""),
            "intentType": data.get("intent_type", ""),
            "action": data.get("action", ""),
            "suggestedReply": data.get("suggested_reply", ""),
        }
    if event == "step":
        # Only sanitized projections carry the ``display`` marker; legacy raw
        # step rows stay internal even when replayed.
        if data.get("display") is not True:
            return None
        return {
            "display": True,
            "stage": data.get("stage", ""),
            "stepKey": data.get("step_key", ""),
            "title": data.get("title", ""),
            "status": data.get("status", ""),
            "durationMs": data.get("duration_ms", 0),
            "elapsedMs": data.get("elapsed_ms", 0),
            "round": data.get("round", 0),
            "tool": data.get("tool", ""),
            "toolCount": data.get("tool_count", 0),
            "resultCount": data.get("result_count"),
            "stepCount": data.get("step_count", 0),
            "reused": bool(data.get("reused")),
            "retryCount": data.get("retry_count", 0),
            "errorCode": data.get("error_code", ""),
            "summary": data.get("summary", ""),
        }
    if event == "thinking":
        return {
            "text": data.get("text", ""),
            "callPoint": data.get("call_point", ""),
            "stage": data.get("stage", ""),
            "index": data.get("index", 0),
            "suppressed": bool(data.get("suppressed")),
            "reason": data.get("reason", ""),
        }
    if event == "error":
        return {"message": data.get("message", ""), "status": data.get("status", 500)}
    # Any future internal-only events stay out of the public contract.
    return None


def chat_response_payload(result: Any, external_user_id: str) -> dict[str, Any]:
    payload = {
        "session_id": result.session_id,
        "user_id": external_user_id,
        "user_created": result.user_created,
        "message_ids": result.message_ids,
        "reply": result.reply,
        "action": result.action,
        "segments": [camelize(item) for item in result.segments],
        "duration_ms": result.duration_ms,
        "request_id": result.request_id,
        "usage": camelize(result.usage),
    }
    if getattr(result, "enterprise_id", ""):
        payload["enterprise_id"] = result.enterprise_id
    terminal = public_terminal(getattr(result, "terminal", None))
    if terminal:
        payload["terminal"] = terminal
    return payload


def public_terminal(terminal: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(terminal, dict) or not terminal.get("kind"):
        return None
    out = {
        "kind": terminal.get("kind", ""),
        "code": terminal.get("code", ""),
        "reason": terminal.get("reason", ""),
    }
    if terminal.get("ticket_id"):
        out["ticketId"] = terminal.get("ticket_id")
    if terminal.get("status"):
        out["status"] = terminal.get("status")
    if terminal.get("created_at"):
        out["createdAt"] = terminal.get("created_at")
    return out


def done_event(result: Any, external_user_id: str) -> dict[str, Any]:
    payload = {
        "sessionId": result.session_id,
        "userId": external_user_id,
        "userCreated": result.user_created,
        "messageIds": result.message_ids,
        "action": result.action,
        "durationMs": result.duration_ms,
        "requestId": result.request_id,
        "usage": camelize(result.usage),
    }
    if getattr(result, "enterprise_id", ""):
        payload["enterpriseId"] = result.enterprise_id
    terminal = public_terminal(getattr(result, "terminal", None))
    if terminal:
        payload["terminal"] = terminal
    return payload


def public_done(data: dict[str, Any], external_user_id: str) -> dict[str, Any]:
    payload = {
        "runId": data.get("run_id", ""),
        "sessionId": data.get("session_id", ""),
        "userId": external_user_id,
        "userCreated": bool(data.get("user_created")),
        "messageIds": data.get("message_ids", []),
        "action": data.get("action", ""),
        "status": data.get("status", "done"),
        "durationMs": data.get("duration_ms", 0),
        "requestId": data.get("request_id", ""),
        "usage": camelize(data.get("usage") or {}),
    }
    terminal = public_terminal(data.get("terminal"))
    if terminal:
        payload["terminal"] = terminal
    return payload


def public_run(data: dict[str, Any], external_user_id: str) -> dict[str, Any]:
    return {
        "runId": data.get("run_id", ""),
        "sessionId": data.get("session_id", ""),
        "userId": external_user_id,
        "userCreated": bool(data.get("user_created")),
        "status": data.get("status", "running"),
    }


def sse_frame(event: str, payload: dict[str, Any], seq: int | None = None) -> str:
    prefix = f"id: {seq}\n" if seq is not None else ""
    return f"{prefix}event: {event}\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


SSE_EVENTS = [
    {
        "event": "run",
        "description": "运行已创建（首帧，携带 runId 供断线续看）",
        "data": {
            "runId": "ab12cd34...",
            "sessionId": "0b9c...",
            "userId": "biz-user-1001",
            "userCreated": False,
            "status": "running",
        },
    },
    {
        "event": "status",
        "description": "上下文加载完成，开始处理",
        "data": {
            "stage": "context",
            "message": "已加载 agent / scenario / 历史上下文",
            "sessionId": "0b9c...",
            "role": "默认场景",
        },
    },
    {
        "event": "step",
        "description": (
            "执行链路节点（仅场景开启「展示执行过程」时出现）；阶段开始先发 status=running，"
            "完成时按 stepKey 更新为 ok/failed/skipped"
        ),
        "data": {
            "display": True,
            "stage": "executor",
            "stepKey": "react_executor:s1",
            "title": "④ 执行器",
            "status": "ok",
            "durationMs": 420,
            "elapsedMs": 1200,
            "round": 0,
            "tool": "知识库检索",
            "toolCount": 1,
            "resultCount": 3,
            "stepCount": 0,
            "reused": False,
            "retryCount": 0,
            "errorCode": "",
            "summary": "调用「知识库检索」成功，返回 3 条",
        },
    },
    {
        "event": "thinking",
        "description": "模型思考片段（仅场景开启展示且本轮未调用工具时出现）",
        "data": {
            "text": "先确认用户意图，再组织答案…",
            "callPoint": "reply_finalizer",
            "stage": "reply_finalizer",
            "index": 1,
            "suppressed": False,
            "reason": "",
        },
    },
    {
        "event": "delta",
        "description": "增量文本（可选，可能多条）",
        "data": {"text": "您", "segmentId": "seg-0-ab12", "intentType": "chat", "index": 0},
    },
    {
        "event": "message",
        "description": "一个回复分段完成",
        "data": {
            "sessionId": "0b9c...",
            "content": "您的订单已到达杭州转运中心。",
            "segmentId": "seg-0-ab12",
            "intentType": "chat",
            "action": "reply",
            "suggestedReply": "",
        },
    },
    {
        "event": "done",
        "description": "本轮对话结束（status=done/aborted）",
        "data": {
            "runId": "ab12cd34...",
            "sessionId": "0b9c...",
            "userId": "biz-user-1001",
            "userCreated": False,
            "messageIds": [12, 13],
            "action": "reply",
            "status": "done",
            "durationMs": 1680,
            "requestId": "3f2c...",
            "terminal": None,
            "usage": {
                "llmCalls": 1,
                "inputTokens": 100,
                "outputTokens": 50,
                "totalTokens": 150,
                "amount": 0.0012,
                "currency": "CNY",
                "fallbackCalls": 0,
                "missingUsageCalls": 0,
            },
        },
    },
    {
        "event": "error",
        "description": "本轮失败；连接结束",
        "data": {"message": "agent is disabled", "status": 409},
    },
]

RUN_SSE_EVENTS = [*SSE_EVENTS]


WS_DOC = {
    "operation_id": "openChatWebSocket",
    "summary": "WebSocket 多轮 Agent 对话",
    "description": (
        "建立连接后服务端先发送 ready。客户端每轮发送一条 chat 帧，"
        "服务端按 status/delta/message/done 推送；连接保持，可继续下一轮。"
        "chat 帧可带可选 reasoningLevel（off / low / medium / high）按轮覆盖思考强度，"
        "省略或 null 沿用模型配置；模型已设显式思考强度时以模型配置为准，"
        "该字段仅在模型思考控制为「默认」时生效；API Key 未授权时返回 403「思考模式不可变」。"
        "握手主推 X-API-Key Header，浏览器等无法设置 Header 的客户端用 ?apiKey= 兜底。"
    ),
    "requires_agent": True,
    "requires_role": True,
    "handshake": {
        "url": "/open/v1/agent/chat/ws",
        "headers": {"X-API-Key": "oh_xxx（优先）"},
        "query": {"apiKey": "oh_xxx（Header 不可用时使用）"},
    },
    "client_frame": {
        "type": "chat",
        "requestId": "c-1",
        "agentId": "2f4c...",
        "roleId": "8f0b...",
        "userId": "biz-user-1001",
        "message": "你好",
        "sessionId": "",
        "reasoningLevel": "high",
    },
    "server_events": [
        {"event": "ready", "description": "连接就绪", "data": {"operationId": "openChatWebSocket"}},
        {"event": "status", "description": "上下文加载完成", "data": {"stage": "context"}},
        {"event": "step", "description": "执行链路节点（场景开启展示时）", "data": {"stage": "executor"}},
        {"event": "thinking", "description": "模型思考片段（场景开启展示且未调用工具时）", "data": {"text": "..."}},
        {"event": "delta", "description": "增量文本", "data": {"text": "您"}},
        {"event": "message", "description": "回复分段完成", "data": {"content": "..."}},
        {"event": "done", "description": "本轮结束", "data": {"sessionId": "..."}},
        {"event": "error", "description": "本轮失败", "data": {"message": "...", "status": 409}},
        {"event": "pong", "description": "心跳响应", "data": {"ts": 1700000000}},
    ],
    "close_codes": [
        {"code": 1000, "reason": "客户端正常关闭"},
        {"code": 1008, "reason": "API Key 无效、吊销或权限不足"},
        {"code": 1011, "reason": "服务端内部错误"},
    ],
}