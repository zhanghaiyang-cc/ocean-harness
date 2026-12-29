"""Built-in web search backed by Aliyun IQS UnifiedSearch.

The API key is an admin-managed tool setting (encrypted in
``oh_mcp_tool_config``); it is never part of the model-visible schema.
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

TOOL_ID = "web_search"
NUM_MIN = 1
NUM_MAX = 10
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
        number = int(settings.iqs_search_max_results)
    upper = max(NUM_MIN, min(int(settings.iqs_search_max_results), NUM_MAX))
    return max(NUM_MIN, min(number, upper))


def _normalize_item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    url = str(raw.get("link") or raw.get("url") or "").strip()
    title = _clean(raw.get("title"), max_chars=200)
    if not url and not title:
        return None
    main_text = _clean(raw.get("mainText") or raw.get("markdownText"))
    snippet = _clean(raw.get("snippet") or raw.get("summary"), max_chars=600)
    if not snippet and main_text:
        snippet = main_text[:600]
    score = raw.get("rerankScore")
    return {
        "title": title or url,
        "url": url,
        "snippet": snippet,
        "published_time": str(raw.get("publishedTime") or "").strip(),
        "hostname": _clean(raw.get("hostname"), max_chars=80),
        "main_text": main_text,
        "score": float(score) if isinstance(score, (int, float)) else None,
    }


def _render_text(query: str, items: list[dict[str, Any]]) -> tuple[str, bool]:
    if not items:
        return "没有搜索到相关结果，可以尝试更换关键词或缩短查询。", False
    lines = [f"搜索「{query}」返回 {len(items)} 条结果："]
    truncated = False
    for index, item in enumerate(items, start=1):
        lines.append(f"{index}. {item['title']}")
        if item["url"]:
            lines.append(f"   链接：{item['url']}")
        source = " · ".join(
            part for part in (item["hostname"], item["published_time"]) if part
        )
        if source:
            lines.append(f"   来源：{source}")
        if item["snippet"]:
            lines.append(f"   摘要：{item['snippet']}")
        main_text = item["main_text"]
        if main_text:
            limit = max(1, int(settings.iqs_search_main_text_chars))
            excerpt = main_text[:limit]
            if len(main_text) > limit:
                excerpt += "…（正文已截断，可用 web_fetch 打开链接读取完整页面）"
                truncated = True
            lines.append(f"   正文节选：{excerpt}")
    text = "\n".join(lines)
    total_limit = max(1000, int(settings.iqs_search_max_output_chars))
    if len(text) > total_limit:
        text = text[:total_limit].rstrip() + "\n…（搜索结果较长，已截断）"
        truncated = True
    return text, truncated


async def handle_web_search(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    query = str(args.get("query") or "").strip()
    if not query:
        return tool_error("query 必填：请提供要搜索的关键词或问题。", {"ok": False, "code": "QUERY_MISSING"})
    if len(query) > 500:
        return tool_error("query 过长，请控制在 500 字符以内。", {"ok": False, "code": "QUERY_TOO_LONG"})

    values = await get_config(IQS_CONFIG_KEY)

    api_key = str(values.get("api_key") or "").strip()
    if not api_key:
        return tool_error(
            "联网搜索尚未配置 API Key：请在管理端「MCP 工具」中找到 web_search，"
            "点击「配置」填写后重试。",
            {"ok": False, "code": "CONFIG_MISSING"},
        )

    num_results = _clamp_num_results(args.get("num_results"))
    engine_type = str(args.get("engine_type") or settings.iqs_search_engine_type).strip()
    payload = {
        "query": query,
        "engineType": engine_type,
        "advancedParams": {"numResults": num_results},
        "contents": {
            "mainText": True,
            "markdownText": False,
            "summary": False,
            "rerankScore": True,
        },
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=settings.iqs_search_timeout_seconds) as client:
            response = await client.post(settings.iqs_search_url, json=payload, headers=headers)
    except httpx.TimeoutException:
        logger.warning("[web_search] request timed out")
        return tool_error("联网搜索请求超时，请稍后重试。", {"ok": False, "code": "TIMEOUT"})
    except httpx.HTTPError as exc:
        logger.warning("[web_search] request failed type={}", type(exc).__name__)
        return tool_error("联网搜索服务连接失败，请稍后重试。", {"ok": False, "code": "NETWORK_ERROR"})

    if response.status_code in {401, 403}:
        return tool_error(
            "联网搜索鉴权失败：请检查管理端配置的 API Key 是否正确或已过期。",
            {"ok": False, "code": "AUTH_FAILED", "status": response.status_code},
        )
    if response.status_code == 429:
        return tool_error(
            "联网搜索触发限流，请稍后重试。",
            {"ok": False, "code": "RATE_LIMITED", "status": response.status_code},
        )
    if response.status_code >= 400:
        logger.warning("[web_search] http error status={}", response.status_code)
        return tool_error(
            f"联网搜索失败（HTTP {response.status_code}），请稍后重试。",
            {"ok": False, "code": "HTTP_ERROR", "status": response.status_code},
        )
    try:
        data = response.json()
    except ValueError:
        return tool_error("联网搜索返回了非 JSON 响应，请稍后重试。", {"ok": False, "code": "BAD_RESPONSE"})
    if not isinstance(data, dict):
        return tool_error("联网搜索返回格式异常，请稍后重试。", {"ok": False, "code": "BAD_RESPONSE"})

    raw_items = data.get("pageItems")
    if not isinstance(raw_items, list):
        nested = data.get("data")
        raw_items = nested if isinstance(nested, list) else []
    items = [item for item in (_normalize_item(raw) for raw in raw_items) if item][:num_results]
    text, truncated = _render_text(query, items)
    search_info = data.get("searchInformation")
    structured = {
        "ok": True,
        "query": query,
        "engine_type": engine_type,
        "count": len(items),
        "items": [
            {
                "title": item["title"],
                "url": item["url"],
                "snippet": item["snippet"],
                "published_time": item["published_time"],
                "hostname": item["hostname"],
                "score": item["score"],
            }
            for item in items
        ],
        "request_id": str(data.get("requestId") or ""),
        "search_time_ms": int(search_info.get("searchTime") or 0)
        if isinstance(search_info, dict)
        else 0,
        "truncated": truncated,
    }
    return tool_ok(text, structured, usable=bool(items))


WEB_SEARCH = McpToolDefinition(
    id=TOOL_ID,
    title="联网搜索",
    description=(
        "联网搜索实时网页，返回标题、链接、摘要和正文节选。"
        "适合按标题或关键词查找新闻、资料和原文入口；"
        "需要完整页面时，再用 web_fetch 打开返回的链接。"
    ),
    remark="阿里云 IQS UnifiedSearch；API Key 由管理端工具配置加密存储，不会进入模型上下文。",
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "搜索关键词或问题，最长 500 字符。"},
            "num_results": {
                "type": "integer",
                "description": f"返回结果数（{NUM_MIN}-{NUM_MAX}），默认 5。",
                "default": 5,
            },
            "engine_type": {
                "type": "string",
                "description": f"搜索引擎类型，默认 {settings.iqs_search_engine_type}；一般无需修改。",
                "default": settings.iqs_search_engine_type,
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
            "truncated": {"type": "boolean"},
        },
    },
    handler=handle_web_search,
    config_schema=IQS_CONFIG_SCHEMA,
    config_key=IQS_CONFIG_KEY,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)
