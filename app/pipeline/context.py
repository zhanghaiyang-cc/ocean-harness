"""Pipeline data contracts and slot argument builders.

This module is pure data + serialization: no LLM, no IO. It may be imported by
any pipeline stage without cycles. The only write performed by the skeleton
lives in ``persist_pipeline_pending_state`` at the single exit of the orchestrator.
"""

from __future__ import annotations

import html as html_lib
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal

from loguru import logger
from pydantic import BaseModel, Field

from app.core.clock import TimeContext
from app.core.config import settings
from app.pipeline.react_types import ReActState, TerminalDecision

MAX_ROUTER_INTENTS = 3

RouteAction = Literal["call_tool", "ask_missing_info", "direct_reply", "cannot_complete"]

RAW_GATE = "pipeline_gate"
RAW_PASSTHROUGH = "pipeline_passthrough"
RAW_QA = "pipeline_qa"
RAW_SUMMARY = "pipeline_summary"
RAW_TERMINAL = "pipeline_terminal"

PENDING_MODE_CANCEL = "cancel"
PENDING_MODE_EXPLAIN = "explain_missing"
PENDING_MODE_SUPPLEMENT = "supplement"

FOLLOWUP_MIN_CHARS = 6

ACTION_REPLY = "reply"
ACTION_REFUSE = "refuse"
ACTION_HANDOFF = "handoff"

FALLBACK_REPLY = "抱歉，我暂时无法完成这个请求，请稍后再试。"

DELIVERY_ASYNC_TASK = "async_task"
DELIVERY_SSE = "sse"

PLUGIN_ARG_KEY_CTX = "_pipeline_ctx"
PLUGIN_ARG_KEY_RUNTIME = "_pipeline_runtime"

GATE_ARGUMENT_KEYS: tuple[str, ...] = (
    "scenario_id",
    "agent_id",
    "session_id",
    "user_message",
    "history_messages",
    "vault_refs_block",
    "image_urls",
    "system_prompt",
    "session_metadata",
)
FINALIZER_ARGUMENT_KEYS: tuple[str, ...] = (
    "scenario_id",
    "agent_id",
    "session_id",
    "user_id",
    "user_basic_info",
    "user_profile",
    "enterprise",
    "enterprise_role",
    "enterprise_department",
    "enterprise_contact_info",
    "user_message",
    "history_messages",
    "vault_refs_block",
    "followup_reference",
    "followup_context",
    "image_urls",
    "system_prompt",
    "reply_format",
    "intents",
    "tool_results",
    "available_tools",
    "session_metadata",
    "resumed_pending",
    "executed_intents",
)


class IntentItem(BaseModel):
    intent_type: str = "chat"
    tool_id: str = ""
    route_action: RouteAction = "call_tool"
    missing_fields: list[str] = Field(default_factory=list)
    direct_reply: str = ""
    reason: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    allow_batch: bool = False
    depends_on: list[str] = Field(default_factory=list)
    separate_reply: bool = False


@dataclass
class ReplySegment:
    segment_id: str = ""
    intent_type: str = ""
    action: str = ACTION_REPLY
    reply: str = ""
    suggested_reply: str = ""
    tool_names: list[str] = field(default_factory=list)
    runtime_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class StreamDelta:
    segment_id: str
    index: int
    intent_type: str
    text: str


@dataclass
class PipelineOutcome:
    action: str = ACTION_REPLY
    final_reply: str = ""
    suggested_reply: str = ""
    raw_response: str = RAW_PASSTHROUGH
    runtime_metadata: dict[str, Any] = field(default_factory=dict)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    selected_tool_names: list[str] = field(default_factory=list)
    pending_input: dict[str, Any] = field(default_factory=dict)
    clear_pending_input: bool = False
    segments: list[ReplySegment] = field(default_factory=list)
    delivery: str = ""
    segments_emitted: bool = False
    terminal: TerminalDecision | None = None


@dataclass
class GateDecision:
    hit: bool = False
    rule: str = ""
    outcome: PipelineOutcome | None = None
    pending_mode: str = ""
    resume_input: dict[str, Any] = field(default_factory=dict)


@dataclass
class TraceBuffer:
    epoch: float
    cursor: float
    entries: list[dict[str, Any]] = field(default_factory=list)


_trace_buffer: ContextVar[TraceBuffer | None] = ContextVar("oh_trace_buffer", default=None)


@dataclass
class PipelineContext:
    scenario_id: str
    session_id: str
    user_message: str
    agent_id: str = ""
    user_id: str = ""
    user_message_id: int | None = None
    user_basic_info: dict[str, Any] = field(default_factory=dict)
    user_profile: str = ""
    enterprise: dict[str, Any] = field(default_factory=dict)
    enterprise_role: str = ""
    enterprise_department: str = ""
    enterprise_contact_info: dict[str, Any] = field(default_factory=dict)
    state_block: str = ""
    history_messages: list[dict[str, str]] = field(default_factory=list)
    vault_refs_block: str = ""
    followup_reference: str = ""
    followup_context: dict[str, Any] = field(default_factory=dict)
    previous_evidence: dict[str, Any] = field(default_factory=dict)
    image_urls: list[str] = field(default_factory=list)
    attachments: list[dict[str, Any]] = field(default_factory=list)
    vision_enabled: bool = False
    system_prompt: str = ""
    time_context: TimeContext = field(default_factory=TimeContext.capture)
    scene_name: str = ""
    session_metadata: dict[str, Any] = field(default_factory=dict)
    trace_id: str = ""
    reasoning_level: str = ""
    execution_mode: str = "chat"
    terminal_mode: str = "off"
    reply_format: str = "normal"
    segment_nonce: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    route_trace: list[dict[str, Any]] = field(default_factory=list)
    pipeline_slots: dict[str, str] = field(default_factory=dict)
    app_rules: list[dict[str, Any]] = field(default_factory=list)
    max_replans: int = 2
    react_state: ReActState = field(default_factory=ReActState)
    emit_reply_segment: Callable[[ReplySegment], Awaitable[None]] | None = None
    emit_stream_segment: Callable[[ReplySegment], Awaitable[None]] | None = None
    emit_stream_delta: Callable[[StreamDelta], Awaitable[None]] | None = None
    stage_span_sink: Callable[[dict[str, Any]], None] | None = None
    memory_task: Any = None
    memory_started_ms: int = 0
    memory_finished_ms: int = 0
    display_enabled: bool = False
    tool_display_used: bool = False
    _epoch: float = field(init=False, default_factory=time.monotonic)
    _stage_clock: float = field(init=False, default_factory=time.monotonic)

    def focus_text(self) -> str:
        """Keywords for evidence previews: the message plus any follow-up target."""

        reference = str((self.followup_context or {}).get("reference") or "")
        parts = [self.user_message, reference or self.followup_reference]
        return " ".join(part for part in parts if part)

    def reset_clock(self, started: float | None = None) -> None:
        self._epoch = self._stage_clock = started if started is not None else time.monotonic()

    def elapsed_seconds(self) -> float:
        return time.monotonic() - self._epoch

    @contextmanager
    def collect_trace(self) -> Iterator[TraceBuffer]:
        """Isolate trace timing inside a concurrently executed step."""
        buffer = TraceBuffer(epoch=self._epoch, cursor=time.monotonic())
        token = _trace_buffer.set(buffer)
        try:
            yield buffer
        finally:
            _trace_buffer.reset(token)

    def flush_trace(self, entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        for entry in entries:
            self.route_trace.append(entry)
            if self.stage_span_sink is not None:
                try:
                    self.stage_span_sink(entry)
                except Exception:  # noqa: BLE001 - observability must never break the pipeline
                    pass
        self._stage_clock = time.monotonic()

    def trace_start(self, stage: str, **payload: Any) -> None:
        """Announce a stage start to the display sink without recording a span.

        Bypasses the trace buffer on purpose: parallel steps must surface their
        running state immediately, while completion spans stay buffered.
        """
        if self.stage_span_sink is None:
            return
        entry = {
            "stage": stage,
            "running": True,
            "elapsed_ms": int((time.monotonic() - self._epoch) * 1000),
            **payload,
        }
        try:
            self.stage_span_sink(entry)
        except Exception:  # noqa: BLE001 - observability must never break the pipeline
            pass

    def trace(self, stage: str, **payload: Any) -> None:
        now = time.monotonic()
        buffer = _trace_buffer.get()
        if buffer is not None:
            payload.setdefault("duration_ms", int((now - buffer.cursor) * 1000))
            payload.setdefault("elapsed_ms", int((now - buffer.epoch) * 1000))
            buffer.cursor = now
            buffer.entries.append({"stage": stage, **payload})
            return
        payload.setdefault("duration_ms", int((now - self._stage_clock) * 1000))
        payload.setdefault("elapsed_ms", int((now - self._epoch) * 1000))
        self._stage_clock = now
        self.route_trace.append({"stage": stage, **payload})
        if self.stage_span_sink is not None:
            try:
                self.stage_span_sink(self.route_trace[-1])
            except Exception:  # noqa: BLE001 - observability must never break the pipeline
                pass


def dict_or_empty(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def execution_context_block(ctx: PipelineContext) -> str:
    """Enterprise block + contact memory shared by planner/reviewer/task/argument stages."""
    from app.services.user_memory import render_execution_context

    return render_execution_context(
        ctx.user_profile,
        ctx.user_basic_info,
        ctx.enterprise,
        role=ctx.enterprise_role,
        department=ctx.enterprise_department,
        contact_info=ctx.enterprise_contact_info,
        max_chars=int(settings.execution_user_context_max_chars),
    )


def clip_text(value: Any, limit: int = 200) -> str:
    text = str(value or "").strip().replace("\n", "\\n")
    return text if len(text) <= limit else text[:limit] + "...(truncated)"


def clip_json(value: Any, limit: int = 400) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return clip_text(text, limit)


def _normalize_followup_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def detect_followup_reference(
    history: list[dict[str, str]],
    user_message: str,
    *,
    min_chars: int = FOLLOWUP_MIN_CHARS,
) -> str:
    """Return the previous assistant line the user is quoting, if any."""
    try:
        rows = [item for item in (history or []) if isinstance(item, dict)]
        assistant_index = -1
        for index in range(len(rows) - 1, -1, -1):
            if str(rows[index].get("role") or "") == "assistant":
                assistant_index = index
                break
        if assistant_index < 0:
            return ""
        content = str(rows[assistant_index].get("content") or "")
        needle = _normalize_followup_text(user_message)
        if len(needle) < max(1, int(min_chars)):
            return ""
        if assistant_index > 0:
            previous = rows[assistant_index - 1]
            if str(previous.get("role") or "") == "user":
                previous_text = _normalize_followup_text(previous.get("content"))
                if needle in previous_text:
                    return ""
        for line in content.splitlines():
            normalized_line = _normalize_followup_text(line)
            if normalized_line and needle in normalized_line:
                return line.strip()
        return ""
    except Exception:  # noqa: BLE001 - detection must never break the pipeline
        return ""


def format_history(
    history: list[dict[str, str]],
    *,
    limit: int = 8,
    per_message_chars: int = 0,
) -> str:
    """Render recent turns as ``role: content`` lines without flattening newlines."""
    rows = list(history or [])
    if limit > 0:
        rows = rows[-limit:]
    lines: list[str] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "")
        if per_message_chars > 0 and len(content) > per_message_chars:
            content = content[:per_message_chars] + "…(truncated)"
        lines.append(f"{item.get('role', 'user')}: {content}")
    return "\n".join(lines)


_REMOTE_PAGING_RE = re.compile(r"content truncated[^<]*?start_index of (\d+)", re.IGNORECASE)


def _largest_list(data: Any) -> list[Any]:
    best: list[Any] = []
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            if len(node) > len(best):
                best = node
            stack.extend(node)
        elif isinstance(node, dict):
            stack.extend(node.values())
    return best


def _describe_json(text: str) -> str:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return ""
    try:
        data = json.loads(text[start : end + 1])
    except (TypeError, ValueError):
        return ""
    items = _largest_list(data)
    if len(items) < 2:
        return ""
    samples: list[str] = []
    for item in items[:3]:
        if isinstance(item, dict):
            pairs = [
                f"{key}={str(value)[:40]}"
                for key, value in item.items()
                if isinstance(value, (str, int, float, bool)) and str(value).strip()
            ]
            samples.append("{" + ", ".join(pairs[:4]) + "}")
        else:
            samples.append(str(item)[:60])
    return (
        f"结构化摘要：解析到 JSON，最大列表共 {len(items)} 条，样例："
        + " | ".join(samples)
    )


_PAGE_CONTENT_KEYS = ("content", "text", "body", "markdown", "html")
_HTML_STYLE_RE = re.compile(r"(?is)<(script|style)\b[^>]*>.*?</\1>")
_HTML_COMMENT_RE = re.compile(r"(?is)<!--.*?-->")
_HTML_BLOCK_RE = re.compile(r"(?is)<(?:br|/p|/div|/li|/tr|/h[1-6])\b[^>]*>")
_HTML_TAG_RE = re.compile(r"(?is)<[^>]+>")
_HTML_TITLE_RE = re.compile(r"(?is)<title\b[^>]*>(.*?)</title>")
_HTML_ANCHOR_RE = re.compile(r"(?is)<a\b[^>]*>(.*?)</a>")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_SPACE_RE = re.compile(r"[ \t\r\f\v\u00a0\u3000]+")
_BLANK_LINE_RE = re.compile(r"\n\s*\n+")


def _html_to_text(raw: str) -> str:
    text = _HTML_STYLE_RE.sub(" ", raw)
    text = _HTML_COMMENT_RE.sub(" ", text)
    text = _HTML_BLOCK_RE.sub("\n", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    text = _SPACE_RE.sub(" ", text)
    text = _BLANK_LINE_RE.sub("\n", text)
    return text.strip()


def _is_page_item(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    return any(
        isinstance(value.get(key), str) and str(value.get(key)).strip()
        for key in _PAGE_CONTENT_KEYS
    )


def _page_items(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, dict):
        if _is_page_item(data):
            return [data]
        for value in data.values():
            found = _page_items(value)
            if found:
                return found
        return []
    if isinstance(data, list):
        pages = [item for item in data if _is_page_item(item)]
        if pages:
            return pages
        for item in data:
            found = _page_items(item)
            if found:
                return found
    return []


def _page_text(item: dict[str, Any]) -> str:
    for key in _PAGE_CONTENT_KEYS:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _page_url(item: dict[str, Any]) -> str:
    for key in ("url", "link", "sourceUrl", "displayUrl"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _anchor_texts(raw: str) -> list[str]:
    seen: set[str] = set()
    texts: list[str] = []
    for fragment in _HTML_ANCHOR_RE.findall(raw):
        text = re.sub(r"\s+", " ", _html_to_text(fragment)).strip()
        if not (2 <= len(text) <= 80) or text in seen:
            continue
        seen.add(text)
        texts.append(text)
    return texts


def _page_digest(item: dict[str, Any]) -> str:
    raw = _page_text(item)
    url = _page_url(item) or "-"
    is_html = "<" in raw and ">" in raw
    text = _html_to_text(raw) if is_html else raw
    title = ""
    if is_html:
        match = _HTML_TITLE_RE.search(raw)
        if match:
            title = re.sub(r"\s+", " ", _html_to_text(match.group(1))).strip()[:80]
    anchors = _anchor_texts(raw) if is_html else []
    candidates = [text for text in anchors if len(text) >= 4 and _CJK_RE.search(text)]
    if not candidates and text:
        candidates = [
            line.strip()
            for line in text.splitlines()
            if 4 <= len(line.strip()) <= 80 and _CJK_RE.search(line)
        ][:20]
    sample = " / ".join(candidates[:8]) if candidates else text[:160].replace("\n", " ")
    return (
        f"页面 {url}：原始 {len(raw)} 字符，正文 {len(text)} 字符，"
        f"标题「{title or '-'}」，链接 {len(anchors)} 个，"
        f"候选条目 {len(candidates)} 条（按可见标题链接估算）；"
        f"样例：{sample or '（无可见正文）'}"
    )


def _load_json(text: str) -> Any | None:
    candidates = [text]
    for start_char, end_char in (("{", "}"), ("[", "]")):
        start = text.find(start_char)
        end = text.rfind(end_char)
        if start >= 0 and end > start:
            candidates.append(text[start : end + 1])
    for candidate in candidates:
        candidate = candidate.strip()
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except (TypeError, ValueError):
            continue
    return None


_ITEM_LINK_RE = re.compile(r"(?m)^\[(\d{1,3})\]\((https?://[^\s)]+)\)[ \t]*$")
_ITEM_SKIP_RE = re.compile(r"^(?:查看更多.*|[\d,.\s]+|.{0,1})$")
_FOCUS_SPLIT_RE = re.compile(r"[^\w\u4e00-\u9fff]+")
_ITEM_INDEX_MAX_CHARS = 2000
_FOCUS_MAX_TERMS = 8


def _item_skip_labels() -> set[str]:
    raw = str(settings.react_item_index_skip_labels or "")
    return {item.strip() for item in raw.split(",") if item.strip()}


def _focus_terms(focus: str) -> list[str]:
    terms: list[str] = []
    for part in _FOCUS_SPLIT_RE.split(focus or ""):
        term = part.strip()
        if len(term) < 2 or term in terms:
            continue
        terms.append(term)
        if len(terms) >= _FOCUS_MAX_TERMS:
            break
    return terms


def _item_title(text: str, start: int, skip_labels: set[str]) -> str:
    pos = start
    for _ in range(12):
        if pos >= len(text):
            return ""
        end = text.find("\n", pos)
        line = (text[pos:] if end < 0 else text[pos:end]).strip()
        pos = len(text) if end < 0 else end + 1
        if not line or line in skip_labels or _ITEM_SKIP_RE.match(line):
            continue
        return line if len(line) <= 80 else ""
    return ""


def _markdown_item_index(text: str, focus: str) -> list[str]:
    """Index a numbered markdown list (e.g. a hot-search board) beyond the window.

    Plain-text lists get no JSON/HTML digest, so a windowed reviewer cannot tell
    whether a later item exists. The index keeps every item's ordinal, title and
    character offset, and links the ones matching the user message.
    """

    matches = list(_ITEM_LINK_RE.finditer(text))
    if len(matches) < 3:
        return []
    terms = _focus_terms(focus)
    skip_labels = _item_skip_labels()
    rows: list[str] = []
    hits: list[str] = []
    for match in matches:
        title = _item_title(text, match.end(), skip_labels)
        if not title:
            continue
        row = f"#{match.group(1)} {title} @{match.start()}"
        hit = next((term for term in terms if term in title), "")
        if hit:
            row += f" ← 命中「{hit}」 {match.group(2)}"
            hits.append(row)
        rows.append(row)
    if not rows:
        return []
    header = (
        f"条目索引（共 {len(rows)} 条；@数字为该条在正文中的字符偏移；"
        "标「命中」的条目与用户消息关键词匹配）："
    )
    body = "\n".join((["命中条目："] + hits if hits else []) + rows)
    return [header + "\n" + body[:_ITEM_INDEX_MAX_CHARS] + ("…" if len(body) > _ITEM_INDEX_MAX_CHARS else "")]


_EVIDENCE_MARKER = re.compile(r"^\s*(?:\d+\s*[.、)]|[-*•])\s+")
_EVIDENCE_NOTE_SEP = "\n\n["


def _split_evidence_note(text: str) -> tuple[str, str]:
    """Separate the trailing ``[...]`` context note from the evidence body.

    ``review_output_preview`` appends a bracketed note about truncation or page
    metadata. It describes the step as a whole, so it must survive block-level
    de-duplication even when the last item block is dropped.
    """

    index = text.rfind(_EVIDENCE_NOTE_SEP)
    if index > 0 and text.endswith("]"):
        return text[:index], text[index:]
    return text, ""


def compact_evidence_preview(text: str, seen: set[str]) -> tuple[str, int]:
    """Drop list-item blocks that already appeared in earlier step previews.

    Different tool steps frequently return overlapping rows (the same search
    hit, page or record). Re-injecting them wastes context and asks the model to
    de-duplicate facts it cannot reliably track across steps. A block starts at
    a list marker; the marker and numbering are ignored while comparing, so
    ``1. same title`` and ``7. same title`` count as one item. ``seen`` is shared
    across every preview injected into the same prompt.
    """

    body, note = _split_evidence_note(str(text or ""))
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in body.splitlines():
        if _EVIDENCE_MARKER.match(line) and current:
            blocks.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        blocks.append(current)

    kept: list[str] = []
    removed = 0
    for block in blocks:
        raw = "\n".join(block).strip()
        normalized = _EVIDENCE_MARKER.sub("", raw, count=1)
        normalized = re.sub(r"\s+", " ", normalized).strip().casefold()
        if normalized and normalized in seen:
            removed += 1
            continue
        if normalized:
            seen.add(normalized)
        kept.append("\n".join(block))
    compacted = "\n".join(kept).strip()
    if not compacted:
        return "", removed
    return compacted + note, removed


def review_output_preview_parts(
    value: Any, limit: int, *, focus: str = ""
) -> tuple[str, list[str]]:
    """Return the reviewer preview body and its trailing notes separately.

    Callers that assemble several previews under one prompt budget need the notes
    as a separate unit: notes explain truncation/digests and must survive when
    the body is shortened, instead of being cut off with the tail of the body.
    """

    text = str(value or "").strip()
    limit = max(0, int(limit))
    if not text or limit <= 0:
        return "", []
    if len(text) <= limit:
        return text, []

    notes: list[str] = []
    paging = _REMOTE_PAGING_RE.search(text)
    if paging:
        notes.append(
            f"远端提示：结果在 {paging.group(1)} 字符处被截断，"
            f"可让工具带 start_index={paging.group(1)} 续读"
        )

    parsed = _load_json(text)
    pages = _page_items(parsed) if parsed is not None else []
    if pages:
        notes.extend(_page_digest(item) for item in pages[:3])
        parts = []
        for item in pages[:2]:
            raw = _page_text(item)
            parts.append(_html_to_text(raw) if "<" in raw else raw)
        full_preview = "\n".join(part for part in parts if part) or text
    elif parsed is not None:
        digest = _describe_json(text)
        if digest:
            notes.append(digest)
        full_preview = text
    elif "<" in text and ">" in text:
        cleaned = _html_to_text(text)
        if cleaned:
            notes.append(_page_digest({"content": text}))
            full_preview = cleaned
        else:
            full_preview = text
    else:
        full_preview = text

    clipped = len(full_preview) > limit
    preview = full_preview[:limit]
    if clipped:
        notes.extend(_markdown_item_index(full_preview, focus))
        notes.append(
            f"系统窗口：以上仅显示前 {limit} 字符（清洗后正文共 {len(full_preview)} 字符，"
            f"原始结果 {len(text)} 字符），这是上下文长度限制，不代表工具没有返回数据，"
            "不要据此判定工具结果缺失"
        )
    elif len(full_preview) < len(text):
        notes.append(
            f"证据说明：原始结果 {len(text)} 字符，以上为清洗后的正文摘要"
            f"（{len(full_preview)} 字符）；摘要中的条目数可用于判断数据是否缺失"
        )
    return preview, notes


def review_output_preview(value: Any, limit: int, *, focus: str = "") -> str:
    """Reviewer evidence: extracted text + item counts instead of raw CSS/HTML.

    Raw page dumps are mostly style/script noise, so the reviewer cannot tell
    whether a page actually contains the requested list. This preview keeps the
    structure that matters (source, item count, samples) and makes the
    system-window truncation explicit.
    """

    preview, notes = review_output_preview_parts(value, limit, focus=focus)
    if not notes:
        return preview
    return preview + "\n\n[" + "；".join(notes) + "]"


def tool_output_preview(value: Any, limit: int) -> str:
    """Clip a tool result for the model without letting the window look like missing data."""
    text = str(value or "").strip()
    limit = max(0, int(limit))
    if not text or limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    notes: list[str] = []
    paging = _REMOTE_PAGING_RE.search(text)
    if paging:
        notes.append(
            f"远端提示：结果在 {paging.group(1)} 字符处被截断，"
            f"可让工具带 start_index={paging.group(1)} 续读"
        )
    digest = _describe_json(text)
    if digest:
        notes.append(digest)
    notes.append(
        f"系统窗口：以上仅显示前 {limit} 字符（原始结果共 {len(text)} 字符），"
        "这是上下文长度限制，不代表工具没有返回数据，不要据此判定工具结果缺失"
    )
    return text[:limit] + "\n\n[" + "；".join(notes) + "]"


def _candidate_summaries(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for spec in candidates or []:
        annotations = spec.get("annotations") or {}
        summaries.append(
            {
                "id": str(spec.get("name") or ""),
                "title": str(annotations.get("title") or spec.get("name") or ""),
                "description": str(spec.get("description") or ""),
                "result_mode": str(annotations.get("resultMode") or ""),
            }
        )
    return summaries


def _plugin_arguments(
    ctx: PipelineContext,
    keys: tuple[str, ...],
    runtime: Any,
    *,
    extra: dict[str, Any] | None = None,
    candidates: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    source: dict[str, Any] = {
        "scenario_id": ctx.scenario_id,
        "agent_id": ctx.agent_id,
        "session_id": ctx.session_id,
        "user_id": ctx.user_id,
        "user_basic_info": dict(ctx.user_basic_info or {}),
        "user_profile": ctx.user_profile,
        "enterprise": dict(ctx.enterprise or {}),
        "enterprise_role": ctx.enterprise_role,
        "enterprise_department": ctx.enterprise_department,
        "enterprise_contact_info": dict(ctx.enterprise_contact_info or {}),
        "user_message": ctx.user_message,
        "history_messages": list(ctx.history_messages or []),
        "vault_refs_block": ctx.vault_refs_block,
        "followup_reference": ctx.followup_reference,
        "followup_context": dict(ctx.followup_context or {}),
        "image_urls": list(ctx.image_urls or []),
        "system_prompt": ctx.system_prompt,
        "reply_format": ctx.reply_format,
        "session_metadata": dict(ctx.session_metadata or {}),
    }
    arguments = {key: source[key] for key in keys if key in source}
    arguments.update(extra or {})
    arguments[PLUGIN_ARG_KEY_CTX] = ctx
    arguments[PLUGIN_ARG_KEY_RUNTIME] = {
        "ctx": ctx,
        "runtime": runtime,
        "candidates": list(candidates or []),
    }
    return arguments


def build_gate_arguments(
    ctx: PipelineContext,
    runtime: Any,
) -> dict[str, Any]:
    return _plugin_arguments(ctx, GATE_ARGUMENT_KEYS, runtime)


def build_finalizer_arguments(
    ctx: PipelineContext,
    intents: list[IntentItem],
    tool_results: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    runtime: Any,
    *,
    resumed_pending: bool = False,
    executed_intents: list[IntentItem] | None = None,
) -> dict[str, Any]:
    return _plugin_arguments(
        ctx,
        FINALIZER_ARGUMENT_KEYS,
        runtime,
        extra={
            "intents": [item.model_dump() for item in intents or []],
            "tool_results": [dict(item) for item in tool_results or []],
            "available_tools": _candidate_summaries(candidates),
            "resumed_pending": bool(resumed_pending),
            "executed_intents": [item.model_dump() for item in executed_intents or []],
        },
        candidates=candidates,
    )


def context_from_arguments(arguments: dict[str, Any]) -> PipelineContext:
    carried = arguments.get(PLUGIN_ARG_KEY_CTX)
    if isinstance(carried, PipelineContext):
        return carried
    metadata = dict_or_empty(arguments.get("session_metadata"))
    pending = arguments.get("pending_input")
    if "pending_input" not in metadata and isinstance(pending, dict) and pending:
        metadata["pending_input"] = pending
    return PipelineContext(
        scenario_id=str(arguments.get("scenario_id") or ""),
        agent_id=str(arguments.get("agent_id") or ""),
        session_id=str(arguments.get("session_id") or ""),
        user_message=str(arguments.get("user_message") or ""),
        user_id=str(arguments.get("user_id") or ""),
        user_basic_info=dict_or_empty(arguments.get("user_basic_info")),
        user_profile=str(arguments.get("user_profile") or ""),
        enterprise=dict_or_empty(arguments.get("enterprise")),
        enterprise_role=str(arguments.get("enterprise_role") or ""),
        enterprise_department=str(arguments.get("enterprise_department") or ""),
        enterprise_contact_info=dict_or_empty(arguments.get("enterprise_contact_info")),
        history_messages=[dict(item) for item in arguments.get("history_messages") or [] if isinstance(item, dict)],
        vault_refs_block=str(arguments.get("vault_refs_block") or ""),
        followup_reference=str(arguments.get("followup_reference") or ""),
        followup_context=dict_or_empty(arguments.get("followup_context")),
        image_urls=[str(item) for item in arguments.get("image_urls") or []],
        system_prompt=str(arguments.get("system_prompt") or ""),
        reply_format=str(arguments.get("reply_format") or "normal"),
        scene_name=str(arguments.get("scene_name") or ""),
        session_metadata=metadata,
    )


def runtime_from_arguments(arguments: dict[str, Any]) -> Any:
    runtime = arguments.get(PLUGIN_ARG_KEY_RUNTIME)
    if isinstance(runtime, dict):
        return runtime.get("runtime")
    return None


def intents_from_dicts(raw: Any) -> list[IntentItem]:
    items: list[IntentItem] = []
    for value in raw or []:
        if isinstance(value, IntentItem):
            items.append(value)
        elif isinstance(value, dict):
            items.append(IntentItem.model_validate(value))
    return items


def build_segment_id(index: int, nonce: str = "") -> str:
    # ``nonce`` keeps the id stable across delta/message events of one pipeline run,
    # so clients merging streamed segments by id do not render the reply twice.
    return f"seg-{int(index)}-{nonce or uuid.uuid4().hex[:8]}"


def segment_to_dict(segment: ReplySegment) -> dict[str, Any]:
    return {
        "segment_id": segment.segment_id,
        "intent_type": segment.intent_type,
        "action": segment.action,
        "reply": segment.reply,
        "suggested_reply": segment.suggested_reply,
        "tool_names": list(segment.tool_names or []),
        "runtime_metadata": dict(segment.runtime_metadata or {}),
    }


def segment_from_dict(raw: Any) -> ReplySegment:
    data = dict_or_empty(raw)
    return ReplySegment(
        segment_id=str(data.get("segment_id") or ""),
        intent_type=str(data.get("intent_type") or ""),
        action=str(data.get("action") or ACTION_REPLY),
        reply=str(data.get("reply") or ""),
        suggested_reply=str(data.get("suggested_reply") or ""),
        tool_names=[str(item) for item in data.get("tool_names") or []],
        runtime_metadata=dict_or_empty(data.get("runtime_metadata")),
    )


def terminal_to_dict(terminal: TerminalDecision | None) -> dict[str, Any] | None:
    if terminal is None:
        return None
    return {
        "kind": terminal.kind,
        "code": terminal.code,
        "reason": terminal.reason,
        "suggested_reply": terminal.suggested_reply,
        "suggested_actions": list(terminal.suggested_actions or []),
        "ticket_id": terminal.ticket_id,
        "created_at": terminal.created_at,
    }


def terminal_from_dict(raw: Any) -> TerminalDecision | None:
    if not isinstance(raw, dict) or not raw.get("kind"):
        return None
    try:
        return TerminalDecision.model_validate(raw)
    except Exception:  # noqa: BLE001 - malformed terminal payload degrades to none
        return None


def outcome_to_dict(outcome: PipelineOutcome) -> dict[str, Any]:
    return {
        "action": outcome.action,
        "final_reply": outcome.final_reply,
        "suggested_reply": outcome.suggested_reply,
        "raw_response": outcome.raw_response,
        "runtime_metadata": dict(outcome.runtime_metadata or {}),
        "tool_results": [dict(item) for item in outcome.tool_results or []],
        "selected_tool_names": list(outcome.selected_tool_names or []),
        "pending_input": dict(outcome.pending_input or {}),
        "clear_pending_input": bool(outcome.clear_pending_input),
        "segments": [segment_to_dict(item) for item in outcome.segments or []],
        "delivery": outcome.delivery,
        "segments_emitted": bool(outcome.segments_emitted),
        "terminal": terminal_to_dict(outcome.terminal),
    }


def outcome_from_dict(raw: Any) -> PipelineOutcome:
    data = dict_or_empty(raw)
    return PipelineOutcome(
        action=str(data.get("action") or ACTION_REPLY),
        final_reply=str(data.get("final_reply") or ""),
        suggested_reply=str(data.get("suggested_reply") or ""),
        raw_response=str(data.get("raw_response") or RAW_PASSTHROUGH),
        runtime_metadata=dict_or_empty(data.get("runtime_metadata")),
        tool_results=[dict(item) for item in data.get("tool_results") or [] if isinstance(item, dict)],
        selected_tool_names=[str(item) for item in data.get("selected_tool_names") or []],
        pending_input=dict_or_empty(data.get("pending_input")),
        clear_pending_input=bool(data.get("clear_pending_input")),
        segments=[segment_from_dict(item) for item in data.get("segments") or [] if isinstance(item, dict)],
        delivery=str(data.get("delivery") or ""),
        segments_emitted=bool(data.get("segments_emitted")),
        terminal=terminal_from_dict(data.get("terminal")),
    )


def gate_decision_to_dict(decision: GateDecision) -> dict[str, Any]:
    return {
        "hit": bool(decision.hit),
        "rule": decision.rule,
        "action": "continue" if not decision.outcome else decision.outcome.action,
        "outcome": outcome_to_dict(decision.outcome) if decision.outcome else None,
        "pending_mode": decision.pending_mode,
        "resume_input": dict(decision.resume_input or {}),
    }


def gate_decision_from_dict(raw: Any) -> GateDecision:
    data = dict_or_empty(raw)
    outcome_raw = data.get("outcome")
    return GateDecision(
        hit=bool(data.get("hit")),
        rule=str(data.get("rule") or ""),
        outcome=outcome_from_dict(outcome_raw) if isinstance(outcome_raw, dict) and outcome_raw else None,
        pending_mode=str(data.get("pending_mode") or ""),
        resume_input=dict_or_empty(data.get("resume_input")),
    )


async def persist_pipeline_pending_state(
    session_repository: Any,
    ctx: PipelineContext,
    outcome: PipelineOutcome,
) -> None:
    """Single write point for pending input state (never inside plugins)."""
    updates: dict[str, Any] | None = None
    if outcome.pending_input:
        updates = {"pending_input": dict(outcome.pending_input)}
    elif outcome.clear_pending_input:
        updates = {"pending_input": {}}
    if updates is None:
        return
    if not ctx.session_id:
        logger.warning("pipeline: skip pending_input write, empty session_id")
        return
    try:
        await session_repository.patch_session_metadata(ctx.session_id, updates)
        ctx.trace("pending_state_persisted", cleared=outcome.clear_pending_input, session_id=ctx.session_id)
    except Exception as exc:  # noqa: BLE001 - a failed write must not block the reply
        logger.warning("pipeline: persist pending_input failed: session_id={}, error={}", ctx.session_id, exc)
        ctx.trace("pending_state_persist_failed", error=str(exc)[:200])
