"""Cross-turn tool evidence: reusable references plus follow-up resolution.

Tools return links (search results, boards, API payloads). The reply only keeps
prose, so a later "25" or "展开" loses every executable entry point. This module
extracts a bounded evidence snapshot from tool results and resolves short
follow-ups against it. Nothing here knows about a specific site or tool.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.pipeline.context import detect_followup_reference

MAX_REFERENCES = 80
MAX_SOURCES = 20
MAX_TOOL_CALLS = 10
MAX_SCAN_CHARS = 200_000
MAX_PARAM_CHARS = 500
MAX_REF_TITLE_CHARS = 120
MAX_REF_URL_CHARS = 1000
MIN_MATCH_CHARS = 3

_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,120})\]\((https?://[^\s)]+)\)")
_URL_RE = re.compile(r"https?://[^\s)\]>\"'，。；]+")
_ORDINAL_RE = re.compile(r"^\s*(?:第\s*)?(\d{1,3})\s*(?:条|项|个|号)?\s*[.。、:：]?\s*$")
_ENUM_LINE_RE = re.compile(
    r"^\s*(?:第\s*)?(\d{1,3})\s*(?:条|项|个|号)?\s*[.、:：)）]\s*(.+?)\s*$"
)
_DEICTIC_RE = re.compile(
    r"^\s*(?:请|帮我|麻烦)?\s*(展开|详细说说|详细讲讲|细说|说说|讲讲|继续|然后呢|"
    r"为什么|怎么回事|详情|具体点|具体说说|具体讲讲|展开说说|展开讲讲|接着说|接着讲)"
    r"\s*[。！？!?]*\s*$"
)
_ACK_WORDS = {
    "好",
    "好的",
    "行",
    "嗯",
    "嗯嗯",
    "谢谢",
    "多谢",
    "收到",
    "明白",
    "知道了",
    "ok",
    "okay",
}
_TITLE_KEYS = ("title", "name", "text", "label", "keyword")
_URL_KEYS = ("url", "link", "href", "source_url", "final_url")


@dataclass
class FollowupContext:
    kind: str = ""
    reference: str = ""
    item_index: int = 0
    url: str = ""
    sources: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return bool(self.kind)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "reference": self.reference,
            "item_index": self.item_index,
            "url": self.url,
            "sources": list(self.sources),
            "tool_calls": [dict(item) for item in self.tool_calls],
        }


def _clean_url(url: Any) -> str:
    text = str(url or "").strip()
    return text.rstrip(".,;:!?)]}，。；：！？）】").strip()[:MAX_REF_URL_CHARS]


def _add_reference(
    refs: list[dict[str, str]], seen: set[str], title: Any, url: Any, tool_id: str
) -> None:
    cleaned = _clean_url(url)
    if not cleaned.startswith("http") or cleaned in seen:
        return
    seen.add(cleaned)
    refs.append(
        {
            "title": re.sub(r"\s+", " ", str(title or "")).strip()[:MAX_REF_TITLE_CHARS],
            "url": cleaned,
            "tool": tool_id,
        }
    )


def _json_references(text: str) -> list[dict[str, str]]:
    body = text.strip()
    if not body or body[0] not in "[{":
        start = body.find("{")
        end = body.rfind("}")
        if start < 0 or end <= start:
            return []
        body = body[start : end + 1]
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        return []
    refs: list[dict[str, str]] = []
    seen: set[str] = set()

    def walk(node: Any, depth: int) -> None:
        if len(refs) >= MAX_REFERENCES or depth > 6:
            return
        if isinstance(node, dict):
            url = next(
                (
                    node[key]
                    for key in _URL_KEYS
                    if isinstance(node.get(key), str) and node[key].startswith("http")
                ),
                "",
            )
            title = next(
                (node[key] for key in _TITLE_KEYS if isinstance(node.get(key), str)),
                "",
            )
            if url:
                _add_reference(refs, seen, title, url, "")
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)

    walk(parsed, 0)
    return refs


def extract_references(text: str, *, tool_id: str = "") -> list[dict[str, str]]:
    chunk = str(text or "")[:MAX_SCAN_CHARS]
    if not chunk:
        return []
    refs: list[dict[str, str]] = []
    seen: set[str] = set()
    for match in _MD_LINK_RE.finditer(chunk):
        _add_reference(refs, seen, match.group(1), match.group(2), tool_id)
        if len(refs) >= MAX_REFERENCES:
            return refs
    if refs:
        return refs
    refs = _json_references(chunk)
    if refs:
        return refs
    for match in _URL_RE.finditer(chunk):
        _add_reference(refs, seen, "", match.group(0), tool_id)
        if len(refs) >= MAX_REFERENCES:
            break
    return refs


def _clip_params(params: dict[str, Any]) -> dict[str, Any]:
    clipped: dict[str, Any] = {}
    for key, value in (params or {}).items():
        if isinstance(value, str):
            clipped[str(key)] = value[:MAX_PARAM_CHARS]
        elif isinstance(value, (int, float, bool)) or value is None:
            clipped[str(key)] = value
        else:
            clipped[str(key)] = json.dumps(value, ensure_ascii=False)[:MAX_PARAM_CHARS]
    return clipped


def build_turn_evidence(ctx: Any, tool_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Snapshot reusable sources, references and tool calls from one turn."""

    refs: list[dict[str, str]] = []
    seen_refs: set[str] = set()
    sources: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    seen_calls: set[str] = set()

    for result in tool_results or []:
        if not isinstance(result, dict):
            continue
        tool_id = str(result.get("tool_name") or "")
        structured = result.get("structured_output") or {}
        if isinstance(structured, dict):
            for key in ("final_url", "url"):
                url = _clean_url(structured.get(key))
                if url.startswith("http") and url not in sources:
                    sources.append(url)
        for ref in extract_references(str(result.get("content") or ""), tool_id=tool_id):
            if ref["url"] in seen_refs:
                continue
            seen_refs.add(ref["url"])
            refs.append(ref)
            if len(refs) >= MAX_REFERENCES:
                break

    state = getattr(ctx, "react_state", None)
    plans = list(getattr(state, "phase_plans", []) or [])
    plan = getattr(state, "plan", None)
    if plan is not None:
        plans.append(plan)
    for item in plans:
        for step in getattr(item, "steps", []) or []:
            if str(getattr(step, "action", "")) != "call_tool":
                continue
            params = _clip_params(dict(getattr(step, "params", {}) or {}))
            for value in params.values():
                url = _clean_url(value)
                if url.startswith("http") and url not in sources:
                    sources.append(url)
            key = json.dumps([step.tool_id, params], ensure_ascii=False, sort_keys=True)
            if key in seen_calls:
                continue
            seen_calls.add(key)
            tool_calls.append({"tool_id": str(getattr(step, "tool_id", "")), "params": params})
            if len(tool_calls) >= MAX_TOOL_CALLS:
                break

    if not refs and not sources and not tool_calls:
        return {}
    return {
        "version": 1,
        "references": refs[:MAX_REFERENCES],
        "sources": sources[:MAX_SOURCES],
        "tool_calls": tool_calls[:MAX_TOOL_CALLS],
    }


def _assistant_contents(history: list[dict[str, str]]) -> list[str]:
    rows: list[str] = []
    for item in reversed(history or []):
        if not isinstance(item, dict) or str(item.get("role") or "") != "assistant":
            continue
        content = str(item.get("content") or "")
        rows.append(content)
    return rows


def _last_assistant_content(history: list[dict[str, str]]) -> str:
    rows = _assistant_contents(history)
    return rows[0] if rows else ""


def _ordinal_line(content: str, needle: str) -> tuple[int, str]:
    match = _ORDINAL_RE.match(needle)
    if not match:
        return 0, ""
    wanted = int(match.group(1))
    for line in content.splitlines():
        enum = _ENUM_LINE_RE.match(line)
        if enum and int(enum.group(1)) == wanted:
            return wanted, line.strip()
    return 0, ""


def _match_norm(text: Any) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", str(text or "")).casefold()


def _match_reference(line: str, references: list[dict[str, str]]) -> str:
    raw = re.sub(
        r"^\s*(?:第\s*)?\d{1,3}\s*(?:条|项|个|号)?\s*[.、:：)）]\s*", "", str(line or "")
    )
    target = _match_norm(raw) or _match_norm(line)
    best_url = ""
    best_len = 0
    for ref in references or []:
        title = _match_norm(ref.get("title"))
        if len(title) < MIN_MATCH_CHARS:
            continue
        if title in target or (len(target) >= MIN_MATCH_CHARS and target in title):
            if len(title) > best_len:
                best_len = len(title)
                best_url = str(ref.get("url") or "")
    return best_url


def _evidence_sources(evidence: dict[str, Any], limit: int = 5) -> list[str]:
    rows = evidence.get("sources") if isinstance(evidence, dict) else None
    return [str(item) for item in (rows or [])[:limit] if str(item).strip()]


def resolve_followup(
    history: list[dict[str, str]],
    user_message: str,
    evidence: dict[str, Any] | None = None,
) -> FollowupContext | None:
    """Resolve a short follow-up into a concrete line/URL from last turn."""

    content = _last_assistant_content(history)
    if not content:
        return None
    raw = str(user_message or "").strip()
    if not raw or raw.casefold() in _ACK_WORDS:
        return None
    refs = list((evidence or {}).get("references") or [])
    sources = _evidence_sources(evidence or {})
    calls = list((evidence or {}).get("tool_calls") or [])[:3]

    index, line = _ordinal_line(content, raw)
    if not line:
        for older in _assistant_contents(history)[1:]:
            index, line = _ordinal_line(older, raw)
            if line:
                break
    if line:
        return FollowupContext(
            kind="item",
            reference=line,
            item_index=index,
            url=_match_reference(line, refs),
            sources=sources,
            tool_calls=calls,
        )

    quote = detect_followup_reference(history, raw)
    if quote:
        return FollowupContext(
            kind="quote",
            reference=quote,
            url=_match_reference(quote, refs),
            sources=sources,
            tool_calls=calls,
        )

    if _DEICTIC_RE.match(raw):
        lines = [item.strip() for item in content.splitlines() if item.strip()]
        return FollowupContext(
            kind="deictic",
            reference=(lines[-1] if lines else "")[:200],
            sources=sources,
            tool_calls=calls,
        )
    return None
