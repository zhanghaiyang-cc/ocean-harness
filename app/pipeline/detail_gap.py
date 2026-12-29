"""Detect "user asked for details, but only a list-page teaser was fetched"."""

from __future__ import annotations

import re
from collections.abc import Iterable

from app.pipeline.react_types import CandidateSelection, StepResult

DETAIL_MARKERS = ("查看更多", "展开全文", "阅读全文", "查看全文")

_DETAIL_REQUEST_RE = re.compile(
    r"详情|详细|具体|细节|展开|全文|完整(?:内容|报道|新闻|文章)|"
    r"讲了什么|说了什么|什么情况|怎么回事|"
    r"第\s*[0-9一二三四五六七八九十百]+\s*(?:条|个|项)|"
    r"这(?:条|个|篇)|该(?:条|个|篇)"
)

# Only labelled links count ("详情/搜索链接：https://..."), so that the many
# navigation links inside a fetched page are not mistaken for detail targets.
_DETAIL_LINK_RE = re.compile(
    r"(?:详情|原文|全文|正文)[^\s：:\n]{0,12}[：:]\s*"
    r"(https?://[^\s<>\"'）)】\]，。；]+)"
)

_FETCH_TOOL_HINTS = ("fetch", "crawl", "browser", "scrape")


def asks_for_detail(user_message: str) -> bool:
    return bool(_DETAIL_REQUEST_RE.search(user_message or ""))


def fetch_tool_name(selection: CandidateSelection | None) -> str:
    if selection is None:
        return ""
    for spec in selection.tools:
        name = str(spec.get("name") or spec.get("id") or "")
        lowered = name.lower()
        if lowered == "web_fetch" or any(hint in lowered for hint in _FETCH_TOOL_HINTS):
            return name
    return ""


def _result_texts(results: Iterable[StepResult]) -> list[str]:
    texts: list[str] = []
    for result in results:
        if result.output:
            texts.append(result.output)
        if result.structured_output:
            texts.append(str(result.structured_output))
    return texts


def has_detail_marker(results: Iterable[StepResult]) -> bool:
    texts = _result_texts(results)
    return any(marker in text for marker in DETAIL_MARKERS for text in texts)


def _normalize_url(url: str) -> str:
    return url.strip().rstrip(".,;，。；、)）]】\"'")


def detail_links(results: Iterable[StepResult]) -> list[str]:
    links: list[str] = []
    for text in _result_texts(results):
        for url in _DETAIL_LINK_RE.findall(text):
            url = _normalize_url(url)
            if url and url not in links:
                links.append(url)
    return links


def fetched_urls(results: Iterable[StepResult]) -> set[str]:
    urls: set[str] = set()
    for result in results:
        payload = result.structured_output or {}
        for key in ("final_url", "url"):
            value = payload.get(key)
            if value:
                urls.add(_normalize_url(str(value)))
    return urls


def pending_detail_links(user_message: str, results: Iterable[StepResult]) -> list[str]:
    """Labelled detail links that the user asked for but no step has fetched yet."""
    if not asks_for_detail(user_message):
        return []
    results = list(results)
    if not has_detail_marker(results):
        return []
    fetched = fetched_urls(results)
    return [
        url for url in detail_links(results) if _normalize_url(url) not in fetched
    ]
