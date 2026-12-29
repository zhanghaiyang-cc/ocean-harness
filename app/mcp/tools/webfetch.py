"""内置网页抓取工具 ``web_fetch``：抓取页面 → 抽正文 → 输出 Markdown。"""

from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

from app.core.config import settings
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import McpToolDefinition
from app.mcp.webfetch_engine import FetchResult, WebFetch

WEB_FETCH_TOOL = "web_fetch"

MIN_OUTPUT_CHARS = 500
MAX_OUTPUT_CHARS = 60000
ERROR_TEXT_LIMIT = 300


def _clamp_max_chars(value: Any) -> int:
    default = max(MIN_OUTPUT_CHARS, min(int(settings.webfetch_max_chars), MAX_OUTPUT_CHARS))
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return default
    return max(MIN_OUTPUT_CHARS, min(limit, MAX_OUTPUT_CHARS))


def _meta_line(result: FetchResult) -> str:
    bits = [f"HTTP {result.status}" if result.status else "无状态码"]
    bits.append(f"正文 {result.chars:,} 字符")
    bits.append(f"{result.elapsed_ms}ms")
    if result.cache_hit:
        bits.append("缓存命中")
    if len(result.redirects):
        bits.append(f"重定向 {len(result.redirects)} 次")
    if result.upgraded_to_https:
        bits.append("已升级 https")
    if result.truncated:
        bits.append("已截断")
    if result.error:
        bits.append(f"⚠ {result.error}")
    return " | ".join(bits)


def _structured(result: FetchResult) -> dict[str, Any]:
    return {
        "url": result.url,
        "final_url": result.final_url,
        "status": result.status,
        "content_type": result.content_type,
        "title": result.title,
        "chars": result.chars,
        "raw_chars": result.raw_chars,
        "truncated": result.truncated,
        "cache_hit": result.cache_hit,
        "elapsed_ms": result.elapsed_ms,
        "redirects": list(result.redirects),
        "upgraded_to_https": result.upgraded_to_https,
        "error": result.error or "",
    }


_DNS_ERROR_MARKERS = ("域名解析失败", "name or service not known", "getaddrinfo")


def _failure_code(message: str) -> str:
    text = (message or "").lower()
    if any(marker in text for marker in _DNS_ERROR_MARKERS):
        return "dns_failed"
    return ""


async def handle_web_fetch(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    url = str(args.get("url") or "").strip()
    if not url:
        return tool_error("url 必填：请提供要抓取的网页地址。")
    max_chars = _clamp_max_chars(args.get("max_chars"))
    refresh = bool(args.get("refresh"))

    try:
        result = await asyncio.to_thread(
            _fetch_sync, url, max_chars=max_chars, refresh=refresh
        )
    except Exception as exc:  # noqa: BLE001 - tool failures are data
        reason = str(exc)[:ERROR_TEXT_LIMIT]
        logger.warning("[web_fetch] failed url={} err={}", url, reason)
        structured: dict[str, Any] = {"url": url}
        code = _failure_code(reason)
        if code:
            structured["code"] = code
        return tool_error(f"抓取失败：{reason}", structured)

    structured = _structured(result)
    if not result.ok:
        reason = result.error or "未提取到正文"
        code = _failure_code(reason)
        if code:
            structured["code"] = code
        return tool_error(f"抓取失败：{reason}\n目标：{url}", structured)

    source = result.final_url or url
    text = f"[{_meta_line(result)}]\n来源：{source}\n\n{result.markdown}"
    return tool_ok(text, structured, usable=True)


def _fetch_sync(url: str, *, max_chars: int, refresh: bool) -> FetchResult:
    return WebFetch().run(url, max_chars=max_chars, force_refresh=refresh)


WEB_FETCH = McpToolDefinition(
    id=WEB_FETCH_TOOL,
    title="网页抓取",
    description=(
        "抓取指定网页并返回正文 Markdown（已去除导航、广告与脚本）。由抓取引擎在本地处理，"
        "不调用模型；需要阅读某个具体网页、核对事实或提取页面信息时使用，"
        "拿到正文后由你自己阅读、归纳再回答。"
        "只在需要网页内容时使用，不要用它访问内网或本机地址。"
        "图片/PDF 等非文本资源会被拒绝；需要登录或强反爬的站点可能只返回登录页；"
        "纯 JS 渲染的页面会提示正文极少，此时不要反复重试同一地址。"
    ),
    remark=(
        "内置抓取引擎（移植自 webfetch MCP）：httpx 抓取 + 正文密度抽取 + markdownify，"
        "SQLite TTL 缓存；初始 URL 与每一跳重定向都做内网/回环拦截（SSRF），"
        "同步实现通过线程池执行，避免阻塞事件循环。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "目标网页地址；可以省略协议，会自动补 https://",
            },
            "max_chars": {
                "type": "integer",
                "description": (
                    f"返回正文的最大字符数（{MIN_OUTPUT_CHARS}-{MAX_OUTPUT_CHARS}），"
                    f"不传默认 {settings.webfetch_max_chars}"
                ),
            },
            "refresh": {
                "type": "boolean",
                "description": "为 true 时跳过本地缓存、重新抓取；需要最新内容时使用",
                "default": False,
            },
        },
        "required": ["url"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "final_url": {"type": "string"},
            "status": {"type": "integer"},
            "title": {"type": "string"},
            "chars": {"type": "integer"},
            "truncated": {"type": "boolean"},
            "cache_hit": {"type": "boolean"},
        },
    },
    handler=handle_web_fetch,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)
