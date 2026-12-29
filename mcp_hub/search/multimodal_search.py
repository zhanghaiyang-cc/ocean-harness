"""Built-in multimodal (image) search backed by Aliyun IQS.

Shares the IQS API key with ``web_search`` through ``IQS_CONFIG_KEY``.
"""

from __future__ import annotations

import html
import re
from typing import Any

import httpx
from loguru import logger

from app.core.config import settings
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import McpToolDefinition
from mcp_hub.credentials import get_config
from mcp_hub.search.iqs_common import IQS_CONFIG_KEY, IQS_CONFIG_SCHEMA

TOOL_ID = "multimodal_search"
NUM_MIN = 1
NUM_MAX = 30
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\r\f\v\u00a0\u3000]+")


def _clean(value: Any, *, max_chars: int = 0) -> str:
    text = _HTML_TAG_RE.sub("", str(value or ""))
    text = html.unescape(text)
    text = _SPACE_RE.sub(" ", text).strip()
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars].rstrip() + "…"
    return text


def _clamp_num_results(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = int(settings.iqs_multimodal_max_results)
    upper = max(NUM_MIN, min(int(settings.iqs_multimodal_max_results), NUM_MAX))
    return max(NUM_MIN, min(number, upper))


def _normalize_item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    image_url = str(raw.get("imageUrl") or "").strip()
    host_url = str(raw.get("hostPageUrl") or raw.get("url") or "").strip()
    if not image_url:
        return None
    width = raw.get("width")
    height = raw.get("height")
    return {
        "title": _clean(raw.get("title"), max_chars=200) or host_url or image_url,
        "image_url": image_url,
        "host_page_url": host_url,
        "published_time": str(raw.get("publishedTime") or "").strip(),
        "width": int(width) if isinstance(width, (int, float)) else 0,
        "height": int(height) if isinstance(height, (int, float)) else 0,
    }


def _render_text(query: str, items: list[dict[str, Any]]) -> str:
    if not items:
        return "没有搜索到相关图片，可以尝试更换关键词或使用更具体的描述。"
    lines = [f"搜索「{query}」返回 {len(items)} 张图片："]
    for index, item in enumerate(items, start=1):
        lines.append(f"{index}. {item['title']}")
        lines.append(f"   图片：{item['image_url']}")
        if item["host_page_url"]:
            lines.append(f"   来源页：{item['host_page_url']}")
        if item["published_time"]:
            lines.append(f"   发布时间：{item['published_time']}")
        if item["width"] and item["height"]:
            lines.append(f"   尺寸：{item['width']}x{item['height']}")
    text = "\n".join(lines)
    total_limit = max(1000, int(settings.iqs_search_max_output_chars))
    if len(text) > total_limit:
        return text[:total_limit].rstrip() + "\n…（图片结果较长，已截断）"
    return text


async def handle_multimodal_search(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    query = str(args.get("query") or "").strip()
    if not query:
        return tool_error("query 必填：请提供要搜索的图片关键词。", {"ok": False, "code": "QUERY_MISSING"})
    if len(query) > 50:
        return tool_error("query 过长，请控制在 50 字符以内。", {"ok": False, "code": "QUERY_TOO_LONG"})

    values = await get_config(IQS_CONFIG_KEY)

    api_key = str(values.get("api_key") or "").strip()
    if not api_key:
        return tool_error(
            "图片搜索尚未配置 API Key：请在管理端「MCP 工具」中找到 web_search 或 "
            "multimodal_search，点击「配置」填写后重试。",
            {"ok": False, "code": "CONFIG_MISSING"},
        )

    num_results = _clamp_num_results(args.get("num_results"))
    engine_type = str(args.get("engine_type") or settings.iqs_multimodal_engine_type).strip()
    payload = {
        "query": query,
        "engineType": engine_type,
        "advancedParams": {"numResults": str(num_results)},
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=settings.iqs_search_timeout_seconds) as client:
            response = await client.post(settings.iqs_multimodal_url, json=payload, headers=headers)
    except httpx.TimeoutException:
        logger.warning("[multimodal_search] request timed out")
        return tool_error("图片搜索请求超时，请稍后重试。", {"ok": False, "code": "TIMEOUT"})
    except httpx.HTTPError as exc:
        logger.warning("[multimodal_search] request failed type={}", type(exc).__name__)
        return tool_error("图片搜索服务连接失败，请稍后重试。", {"ok": False, "code": "NETWORK_ERROR"})

    if response.status_code in {401, 403}:
        return tool_error(
            "图片搜索鉴权失败：请检查管理端配置的 API Key 是否正确或已过期。",
            {"ok": False, "code": "AUTH_FAILED", "status": response.status_code},
        )
    if response.status_code == 429:
        return tool_error(
            "图片搜索触发限流，请稍后重试。",
            {"ok": False, "code": "RATE_LIMITED", "status": response.status_code},
        )
    if response.status_code >= 400:
        logger.warning("[multimodal_search] http error status={}", response.status_code)
        return tool_error(
            f"图片搜索失败（HTTP {response.status_code}），请稍后重试。",
            {"ok": False, "code": "HTTP_ERROR", "status": response.status_code},
        )
    try:
        data = response.json()
    except ValueError:
        return tool_error("图片搜索返回了非 JSON 响应，请稍后重试。", {"ok": False, "code": "BAD_RESPONSE"})
    if not isinstance(data, dict):
        return tool_error("图片搜索返回格式异常，请稍后重试。", {"ok": False, "code": "BAD_RESPONSE"})

    raw_items = data.get("imageItems")
    if not isinstance(raw_items, list):
        raw_items = []
    items = [item for item in (_normalize_item(raw) for raw in raw_items) if item][:num_results]
    search_info = data.get("searchInformation")
    structured = {
        "ok": True,
        "query": query,
        "engine_type": engine_type,
        "count": len(items),
        "items": items,
        "request_id": str(data.get("requestId") or ""),
        "search_time_ms": int(search_info.get("searchTime") or 0)
        if isinstance(search_info, dict)
        else 0,
    }
    return tool_ok(_render_text(query, items), structured, usable=bool(items))


MULTIMODAL_SEARCH = McpToolDefinition(
    id=TOOL_ID,
    title="多模态图片搜索",
    description=(
        "联网图片搜索，根据文字查询返回图片直链和来源网页。"
        "适合找配图、素材或核实图片出处；"
        "图片直链可能防盗链，需要转存时可用 oss_put_file 的 source_url。"
    ),
    remark="阿里云 IQS MultimodalSearch；与 web_search 共用同一把 API Key，加密存储。",
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "图片搜索关键词，最长 50 字符。"},
            "num_results": {
                "type": "integer",
                "description": f"返回图片数（{NUM_MIN}-{NUM_MAX}），默认 10。",
                "default": 10,
            },
            "engine_type": {
                "type": "string",
                "description": (
                    f"搜索引擎类型，默认 {settings.iqs_multimodal_engine_type}；"
                    "可选 MultimodalSpeed / MultimodalSpeedAdvanced。"
                ),
                "default": settings.iqs_multimodal_engine_type,
            },
        },
        "required": ["query"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "query": {"type": "string"},
            "count": {"type": "integer"},
            "items": {"type": "array"},
            "request_id": {"type": "string"},
        },
    },
    handler=handle_multimodal_search,
    config_schema=IQS_CONFIG_SCHEMA,
    config_key=IQS_CONFIG_KEY,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)
