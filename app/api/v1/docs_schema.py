from __future__ import annotations

from typing import Any

ERROR_RESPONSES: dict[int, dict[str, Any]] = {
    400: {"description": "请求参数错误（如 n 大于 1、模型不支持图片输入）"},
    401: {"description": "API Key 缺失、无效或已吊销"},
    403: {"description": "该 API Key 未授权该模型，或模型未开启转发"},
    404: {"description": "模型不存在或未开启转发"},
    429: {"description": "API Key 今日转发 Token 用量已达上限"},
}

_RELAY_FLAGS = {"x-requires-agent": False, "x-requires-role": False}


def _response(description: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {"description": description, "content": {"application/json": {"schema": schema}}}


def _sse_response(description: str, example: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {
            "text/event-stream": {
                "schema": {
                    "type": "string",
                    "description": "SSE 数据帧，每帧形如 data: <JSON>，以空行分隔",
                    "example": example,
                }
            }
        },
    }


_OPENAI_REQUEST = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "required": ["model", "messages"],
                "properties": {
                    "model": {
                        "type": "string",
                        "description": "模型标识（providerKey），见 GET /v1/models",
                        "example": "deepseek-v3",
                    },
                    "messages": {
                        "type": "array",
                        "description": "对话消息列表，按 OpenAI 格式传入；图片输入时 content 可为多段数组（仅 vision 模型）",
                        "items": {
                            "type": "object",
                            "required": ["role", "content"],
                            "properties": {
                                "role": {
                                    "type": "string",
                                    "enum": ["system", "user", "assistant", "tool"],
                                    "description": "消息角色",
                                },
                                "content": {
                                    "type": "string",
                                    "description": "文本内容；多模态时替换为 {\"type\":\"text\"|\"image_url\",...} 数组",
                                },
                            },
                        },
                        "example": [{"role": "user", "content": "你好"}],
                    },
                    "stream": {
                        "type": "boolean",
                        "default": False,
                        "description": "true 时以 text/event-stream 流式返回",
                    },
                    "temperature": {
                        "type": "number",
                        "description": "采样温度；模型配置了固定温度时忽略此参数",
                    },
                    "top_p": {"type": "number"},
                    "max_tokens": {"type": "integer", "description": "最大输出 Token 数"},
                    "n": {
                        "type": "integer",
                        "default": 1,
                        "description": "仅支持 1，大于 1 返回 400",
                    },
                    "tools": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "OpenAI 工具（函数）定义列表",
                    },
                    "tool_choice": {
                        "type": "string",
                        "description": "auto / none / required，或指定工具名",
                    },
                    "response_format": {
                        "type": "object",
                        "description": "如 {\"type\": \"json_object\"}，需上游模型支持",
                    },
                },
                "example": {
                    "model": "deepseek-v3",
                    "messages": [{"role": "user", "content": "你好"}],
                    "stream": False,
                },
            }
        }
    },
}

_OPENAI_RESPONSE = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "上游返回的消息 ID"},
        "object": {"type": "string", "example": "chat.completion"},
        "created": {"type": "integer", "description": "Unix 时间戳（秒）"},
        "model": {"type": "string", "description": "本次调用使用的模型标识"},
        "choices": {
            "type": "array",
            "items": {"type": "object"},
            "description": "候选结果，OpenAI 结构",
        },
        "usage": {
            "type": "object",
            "description": "Token 用量（同步落库计费）",
            "properties": {
                "prompt_tokens": {"type": "integer"},
                "completion_tokens": {"type": "integer"},
                "total_tokens": {"type": "integer"},
            },
        },
    },
    "example": {
        "id": "chatcmpl-x",
        "object": "chat.completion",
        "created": 1764547200,
        "model": "deepseek-v3",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "你好，有什么可以帮你？"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 8, "completion_tokens": 12, "total_tokens": 20},
    },
}

_ANTHROPIC_REQUEST = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "required": ["model", "max_tokens", "messages"],
                "properties": {
                    "model": {
                        "type": "string",
                        "description": "模型标识（providerKey），见 GET /v1/models",
                        "example": "deepseek-v3",
                    },
                    "max_tokens": {
                        "type": "integer",
                        "description": "最大输出 Token 数（Anthropic 协议必填）",
                    },
                    "system": {
                        "type": "string",
                        "description": "系统提示词；也可传内容块数组",
                    },
                    "messages": {
                        "type": "array",
                        "description": "按 Anthropic 格式传入，role 仅 user / assistant；图片输入时 content 可为内容块数组（仅 vision 模型）",
                        "items": {
                            "type": "object",
                            "required": ["role", "content"],
                            "properties": {
                                "role": {
                                    "type": "string",
                                    "enum": ["user", "assistant"],
                                    "description": "消息角色",
                                },
                                "content": {
                                    "type": "string",
                                    "description": "文本内容；或 {\"type\":\"text\"|\"image\"|\"tool_use\"|\"tool_result\",...} 数组",
                                },
                            },
                        },
                        "example": [{"role": "user", "content": "你好"}],
                    },
                    "stream": {
                        "type": "boolean",
                        "default": False,
                        "description": "true 时以 text/event-stream 流式返回 Anthropic 事件",
                    },
                    "temperature": {
                        "type": "number",
                        "description": "采样温度；模型配置了固定温度时忽略此参数",
                    },
                    "top_p": {"type": "number"},
                    "tools": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Anthropic 工具定义列表",
                    },
                    "tool_choice": {
                        "type": "object",
                        "description": "如 {\"type\": \"auto\"}",
                    },
                },
                "example": {
                    "model": "deepseek-v3",
                    "max_tokens": 1024,
                    "messages": [{"role": "user", "content": "你好"}],
                    "stream": False,
                },
            }
        }
    },
}

_ANTHROPIC_RESPONSE = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "上游返回的消息 ID"},
        "type": {"type": "string", "example": "message"},
        "role": {"type": "string", "example": "assistant"},
        "model": {"type": "string", "description": "本次调用使用的模型标识"},
        "content": {
            "type": "array",
            "items": {"type": "object"},
            "description": "Anthropic 内容块列表（text / tool_use）",
        },
        "stop_reason": {"type": "string", "example": "end_turn"},
        "usage": {
            "type": "object",
            "description": "Token 用量（同步落库计费）",
            "properties": {
                "input_tokens": {"type": "integer"},
                "output_tokens": {"type": "integer"},
            },
        },
    },
    "example": {
        "id": "msg_x",
        "type": "message",
        "role": "assistant",
        "model": "deepseek-v3",
        "content": [{"type": "text", "text": "你好，有什么可以帮你？"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 8, "output_tokens": 12},
    },
}

_RESPONSES_REQUEST = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "required": ["model", "input"],
                "properties": {
                    "model": {
                        "type": "string",
                        "description": "模型标识（providerKey），见 GET /v1/models",
                        "example": "deepseek-v3",
                    },
                    "input": {
                        "type": "string",
                        "description": "用户输入；也可为 item 数组（message / function_call / function_call_output / reasoning），支持 Codex 等 Responses 客户端",
                        "example": "你好",
                    },
                    "instructions": {
                        "type": "string",
                        "description": "系统指令，置于消息列表最前",
                    },
                    "stream": {
                        "type": "boolean",
                        "default": False,
                        "description": "true 时以 Responses SSE 事件流返回（response.created / output_text.delta / response.completed 等）",
                    },
                    "temperature": {
                        "type": "number",
                        "description": "采样温度；模型配置了固定温度时忽略此参数",
                    },
                    "max_output_tokens": {
                        "type": "integer",
                        "description": "最大输出 Token 数",
                    },
                    "tools": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Responses 工具定义（function / namespace）；内置托管工具会被忽略",
                    },
                    "tool_choice": {
                        "type": "string",
                        "description": "auto / none / required，或指定工具",
                    },
                    "reasoning": {
                        "type": "object",
                        "description": "如 {\"effort\": \"high\"}；模型已设显式思考强度时忽略此参数，仅模型思考控制为「默认」且 Key 允许控制思考强度时生效",
                    },
                },
                "example": {
                    "model": "deepseek-v3",
                    "input": "你好",
                    "stream": False,
                },
            }
        }
    },
}

_RESPONSES_RESPONSE = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "响应 ID"},
        "object": {"type": "string", "example": "response"},
        "status": {
            "type": "string",
            "description": "completed / incomplete / failed",
        },
        "model": {"type": "string", "description": "本次调用使用的模型标识"},
        "output": {
            "type": "array",
            "items": {"type": "object"},
            "description": "输出 item 列表（reasoning / message / function_call）",
        },
        "incomplete_details": {
            "type": "object",
            "description": "截断时如 {\"reason\": \"max_output_tokens\"}",
            "nullable": True,
        },
        "usage": {
            "type": "object",
            "description": "Token 用量（同步落库计费）",
            "properties": {
                "input_tokens": {"type": "integer"},
                "output_tokens": {"type": "integer"},
                "total_tokens": {"type": "integer"},
            },
        },
    },
    "example": {
        "id": "resp_x",
        "object": "response",
        "status": "completed",
        "model": "deepseek-v3",
        "output": [
            {
                "type": "message",
                "id": "msg_x",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "ok", "annotations": []}],
            }
        ],
        "usage": {"input_tokens": 8, "output_tokens": 12, "total_tokens": 20},
    },
}

MODELS_OPENAPI: dict[str, Any] = {
    **_RELAY_FLAGS,
    "parameters": [
        {
            "name": "Anthropic-Version",
            "in": "header",
            "required": False,
            "description": "传入任意版本值（如 2023-06-01）时，按 Anthropic 模型列表格式返回",
            "schema": {"type": "string"},
        }
    ],
    "responses": {
        200: _response(
            "OpenAI 格式为 {object: list, data: [...]}；带 Anthropic-Version 头时返回 Anthropic 格式",
            {
                "type": "object",
                "properties": {
                    "object": {"type": "string", "example": "list"},
                    "data": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "description": "模型标识（providerKey）"},
                                "object": {"type": "string", "example": "model"},
                                "created": {"type": "integer", "description": "创建时间 Unix 秒"},
                                "owned_by": {"type": "string", "example": "ocean-harness"},
                                "model_type": {"type": "string", "enum": ["task", "embedding"]},
                                "vision_supported": {
                                    "type": "boolean",
                                    "description": "该模型是否接受图片输入（工作站据此声明视觉能力）",
                                    "example": False,
                                },
                            },
                        },
                    },
                },
                "example": {
                    "object": "list",
                    "data": [
                        {
                            "id": "deepseek-v3",
                            "model_type": "task",
                            "object": "model",
                            "created": 1764547200,
                            "owned_by": "ocean-harness",
                            "vision_supported": False,
                        }
                    ],
                },
            },
        ),
        **ERROR_RESPONSES,
    },
}

OPENAI_CHAT_OPENAPI: dict[str, Any] = {
    **_RELAY_FLAGS,
    "requestBody": _OPENAI_REQUEST,
    "responses": {
        200: {
            **_response("OpenAI 兼容响应；stream=true 时改走 SSE", _OPENAI_RESPONSE),
            "content": {
                "application/json": {"schema": _OPENAI_RESPONSE},
                "text/event-stream": _sse_response(
                    "流式增量：每帧 data: <chat.completion.chunk>，以 data: [DONE] 结束",
                    'data: {"id":"chatcmpl-x","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"你好"}}]}\n\ndata: [DONE]\n\n',
                )["content"]["text/event-stream"],
            },
        },
        **ERROR_RESPONSES,
    },
}

ANTHROPIC_MESSAGES_OPENAPI: dict[str, Any] = {
    **_RELAY_FLAGS,
    "requestBody": _ANTHROPIC_REQUEST,
    "responses": {
        200: {
            **_response("Anthropic 兼容响应；stream=true 时改走 SSE", _ANTHROPIC_RESPONSE),
            "content": {
                "application/json": {"schema": _ANTHROPIC_RESPONSE},
                "text/event-stream": _sse_response(
                    "流式事件：message_start / content_block_delta / message_stop 等",
                    'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_x","role":"assistant","content":[]}}\n\n',
                )["content"]["text/event-stream"],
            },
        },
        **ERROR_RESPONSES,
    },
}

OPENAI_RESPONSES_OPENAPI: dict[str, Any] = {
    **_RELAY_FLAGS,
    "requestBody": _RESPONSES_REQUEST,
    "responses": {
        200: {
            **_response("Responses API 兼容响应；stream=true 时改走 SSE", _RESPONSES_RESPONSE),
            "content": {
                "application/json": {"schema": _RESPONSES_RESPONSE},
                "text/event-stream": _sse_response(
                    "流式事件：response.created / response.output_text.delta / response.completed 等",
                    'event: response.completed\ndata: {"type":"response.completed",'
                    '"response":{"id":"resp_x","status":"completed"}}\n\n',
                )["content"]["text/event-stream"],
            },
        },
        **ERROR_RESPONSES,
    },
}

EMBEDDINGS_OPENAPI: dict[str, Any] = {
    **_RELAY_FLAGS,
    "responses": {
        200: _response(
            "向量按输入顺序返回，model 为 Ocean 标识",
            {
                "type": "object",
                "example": {
                    "model": "ocean-embed",
                    "object": "list",
                    "data": [{"index": 0, "object": "embedding", "embedding": [0.2, -0.1]}],
                    "usage": {"prompt_tokens": 2, "total_tokens": 2},
                },
            },
        ),
        **ERROR_RESPONSES,
        400: {"description": "输入无效或上游不支持该参数"},
        413: {"description": "输入超过上游请求大小限制"},
        429: {"description": "今日转发额度已用尽或上游限流"},
        502: {"description": "上游向量服务失败或响应异常"},
        504: {"description": "上游向量服务超时"},
    },
}
