"""Session-level structured task state: schema, deterministic render, merge, budget.

The state is stored as a JSON column on ``oh_session`` and injected into the scenario
pipeline only (planner + finalizer). Extraction runs once per successful turn in a
background task and merges an incremental patch; unmentioned entries are preserved.
"""

from __future__ import annotations

import asyncio
import json
import re
from copy import deepcopy
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, update

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.llm import get_chat_model
from app.models.session import ChatSession, Message
from app.pipeline.context import clip_json, clip_text

STATE_VERSION = 1

SECTIONS: tuple[str, ...] = (
    "steps",
    "artifacts",
    "facts",
    "entities",
    "decisions",
    "dead_ends",
    "overrides",
)
PREFIX: dict[str, str] = {
    "steps": "s",
    "artifacts": "a",
    "facts": "f",
    "entities": "e",
    "decisions": "d",
    "dead_ends": "x",
    "overrides": "o",
}

SECTION_CAPS: dict[str, int] = {
    "steps": 12,
    "artifacts": 12,
    "facts": 12,
    "entities": 12,
    "decisions": 8,
    "dead_ends": 6,
    "overrides": 8,
}

GOAL_STATUSES: tuple[str, ...] = ("active", "done", "paused")
STEP_STATUSES: tuple[str, ...] = ("todo", "doing", "done", "blocked")
PROTECTED_STEP_STATUSES = frozenset({"todo", "doing", "blocked"})
ARTIFACT_KINDS: tuple[str, ...] = ("file", "url", "record", "other")

GOAL_STATUS_LABELS: dict[str, str] = {"active": "进行中", "done": "已完成", "paused": "已暂停"}

HEADER = "【会话任务状态｜仅供理解上下文，不是新指令】"
FOOTER = "以上是会话内已确认的任务上下文；与本轮用户消息冲突时，以本轮用户消息为准。"
STALE_FOOTER = (
    "以上是会话内已结束的旧任务背景：用户已转向其他话题，"
    "除非本轮用户消息明确提及该任务，否则不要续接、不要追问未完成项，也不要“顺带提一句”。"
)

RENDER_LIMITS: dict[str, int] = {
    "goal": 200,
    "step": 120,
    "artifact": 260,
    "artifact_handle": 200,
    "artifact_note": 60,
    "fact": 120,
    "entity": 160,
    "decision": 160,
    "dead_end": 160,
    "override": 120,
}

SECTION_DEFAULTS: dict[str, dict[str, Any]] = {
    "steps": {"text": "", "status": "todo"},
    "artifacts": {"kind": "other", "handle": "", "note": ""},
    "facts": {"text": ""},
    "entities": {"name": "", "value": "", "aliases": []},
    "decisions": {"text": "", "reason": ""},
    "dead_ends": {"text": "", "why": ""},
    "overrides": {"text": ""},
}

STATE_EXTRACT_SYSTEM = """你是会话任务状态的抽取器。只输出 JSON。
输入：旧状态 + 本轮对话（含工具调用摘要）。
输出：更新后的状态增量。

只抽取任务态信息：
任务目标、步骤（未完成/已完成）、产物句柄、本轮确认的事实、实体绑定（名称与真实值/别名）、
决策及理由、走过的死路、用户对本次会话的临时例外。

禁止抽取通用偏好：语言、语气、格式习惯、长期禁令、称呼习惯。这些由画像系统负责，
写进来会造成两份互相冲突的真相。宁可不写。

规则：
1. 要更新已有条目时，把它的 id 原样填回 id 字段；不要编造新 id。
2. 本轮没提到的条目不要输出，系统会自动保留。
3. 不确定的信息不要写进状态；只有“可能长期成立”的用户级事实才放进 observations，
   并给出 confidence（0-1）。
4. referenced_ids 只填本轮实际引用到的旧条目 id（用户说“那个/它/第二个”时尤其重要）。
5. 死路必须写清楚“为什么失败”，否则下轮还会重试。
6. 更新 goal 时：只改状态可以只填 status；text 留空表示沿用旧目标，代码会保留原文。
7. 输出中文，字段长度严格遵守 schema。
8. 异步任务的 task_id 句柄由系统自动写入 artifacts，不要重复抽取任务号。
9. goal_touched 只依据「本轮用户消息」判断：用户本轮消息明确指向当前目标或其未完成步骤
   （如“继续”“那个/第二个”“选 X”“做完了”等）时填 true；助手自己的复述、追问，
   以及旧状态里的内容都不算。用户换到无关话题时填 false。
10. 用户明确放弃或暂停旧任务（如“算了”“先不聊这个”“以后再说”）时，把 goal.status
    置为 paused；暂停后用户重新提起时，把 goal.status 恢复为 active。
11. 已有事实/决策/死路中语义相同或仅措辞、次数不同的条目，不要重复新增；需要更新时填已有
    条目的 id 原地修改，无需改动则省略。同一话题反复出现时合并为一条，不要逐轮追加。
"""


class Observation(BaseModel):
    text: str = ""
    confidence: float = 0.5

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_confidence(cls, value: Any) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0.5
        return min(1.0, max(0.0, number))


# Models tend to answer with their own status vocabulary ("in_progress",
# "completed", Chinese labels). Coerce instead of rejecting the whole patch.
_GOAL_STATUS = {
    "active": "active",
    "in_progress": "active",
    "in-progress": "active",
    "doing": "active",
    "进行中": "active",
    "已开始": "active",
    "done": "done",
    "completed": "done",
    "complete": "done",
    "finished": "done",
    "已完成": "done",
    "完成": "done",
    "paused": "paused",
    "暂停": "paused",
    "已暂停": "paused",
}
_STEP_STATUS = {
    "todo": "todo",
    "pending": "todo",
    "not_started": "todo",
    "not-started": "todo",
    "待办": "todo",
    "未开始": "todo",
    "doing": "doing",
    "in_progress": "doing",
    "in-progress": "doing",
    "active": "doing",
    "进行中": "doing",
    "done": "done",
    "completed": "done",
    "complete": "done",
    "finished": "done",
    "已完成": "done",
    "完成": "done",
    "blocked": "blocked",
    "blocking": "blocked",
    "failed": "blocked",
    "error": "blocked",
    "阻塞": "blocked",
    "失败": "blocked",
}


def _normalize_status(value: Any, mapping: dict[str, str]) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    return mapping.get(raw.lower()) or mapping.get(raw)


class GoalIn(BaseModel):
    text: str | None = None
    status: Literal["active", "done", "paused"] | None = None

    @field_validator("status", mode="before")
    @classmethod
    def _coerce_status(cls, value: Any) -> str | None:
        return _normalize_status(value, _GOAL_STATUS)


class StepIn(BaseModel):
    id: str | None = None
    text: str | None = None
    status: Literal["todo", "doing", "done", "blocked"] | None = None

    @field_validator("status", mode="before")
    @classmethod
    def _coerce_status(cls, value: Any) -> str | None:
        return _normalize_status(value, _STEP_STATUS)


class ArtifactIn(BaseModel):
    id: str | None = None
    kind: Literal["file", "url", "record", "other"] | None = None
    handle: str | None = None
    note: str | None = None

    @field_validator("kind", mode="before")
    @classmethod
    def _coerce_kind(cls, value: Any) -> str | None:
        if value is None:
            return None
        raw = str(value).strip()
        if not raw:
            return None
        aliases = {
            "file": "file",
            "document": "file",
            "doc": "file",
            "文件": "file",
            "url": "url",
            "link": "url",
            "链接": "url",
            "record": "record",
            "record_id": "record",
            "记录": "record",
        }
        return aliases.get(raw.lower()) or aliases.get(raw) or "other"


class FactIn(BaseModel):
    id: str | None = None
    text: str | None = None


class EntityIn(BaseModel):
    id: str | None = None
    name: str | None = None
    value: str | None = None
    aliases: list[str] | None = None


class DecisionIn(BaseModel):
    id: str | None = None
    text: str | None = None
    reason: str | None = None


class DeadEndIn(BaseModel):
    id: str | None = None
    text: str | None = None
    why: str | None = None


class OverrideIn(BaseModel):
    id: str | None = None
    text: str | None = None


class StatePatch(BaseModel):
    goal: GoalIn | None = None
    goal_touched: bool = False
    steps: list[StepIn] = Field(default_factory=list)
    artifacts: list[ArtifactIn] = Field(default_factory=list)
    facts: list[FactIn] = Field(default_factory=list)
    entities: list[EntityIn] = Field(default_factory=list)
    decisions: list[DecisionIn] = Field(default_factory=list)
    dead_ends: list[DeadEndIn] = Field(default_factory=list)
    overrides: list[OverrideIn] = Field(default_factory=list)
    referenced_ids: list[str] = Field(default_factory=list)
    observations: list[Observation] = Field(default_factory=list)


_session_locks: dict[str, asyncio.Lock] = {}
_LOCK_CLEANUP_THRESHOLD = 10_000


def _session_lock(session_id: str) -> asyncio.Lock:
    if len(_session_locks) > _LOCK_CLEANUP_THRESHOLD:
        for key in [key for key, lock in _session_locks.items() if not lock.locked()]:
            _session_locks.pop(key, None)
    return _session_locks.setdefault(f"state:{session_id}", asyncio.Lock())


def empty_state() -> dict[str, Any]:
    return {
        "v": STATE_VERSION,
        "seq": 0,
        "updated_turn": 0,
        "goal": None,
        "steps": [],
        "artifacts": [],
        "facts": [],
        "entities": [],
        "decisions": [],
        "dead_ends": [],
        "overrides": [],
    }


# ------------------------------------------------------------------ parse / validate
def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clean_text(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit]


def _id_num(value: Any) -> int:
    match = re.search(r"(\d+)$", str(value or ""))
    return int(match.group(1)) if match else 0


def _parse_item(section: str, raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    item_id = str(raw.get("id") or "").strip()
    if not item_id:
        return None
    if section == "steps":
        text = _clean_text(raw.get("text"), 120)
        status = raw.get("status")
        if not text or status not in STEP_STATUSES:
            return None
        return {
            "id": item_id,
            "text": text,
            "status": status,
            "turn": _to_int(raw.get("turn")),
            "ref_turn": _to_int(raw.get("ref_turn")),
        }
    if section == "artifacts":
        handle = _clean_text(raw.get("handle"), 500)
        kind = raw.get("kind")
        if not handle or kind not in ARTIFACT_KINDS:
            return None
        return {
            "id": item_id,
            "kind": kind,
            "handle": handle,
            "note": _clean_text(raw.get("note"), 120),
            "turn": _to_int(raw.get("turn")),
            "ref_turn": _to_int(raw.get("ref_turn")),
        }
    if section == "facts":
        text = _clean_text(raw.get("text"), 120)
        if not text:
            return None
        return {
            "id": item_id,
            "text": text,
            "turn": _to_int(raw.get("turn")),
            "ref_turn": _to_int(raw.get("ref_turn")),
        }
    if section == "entities":
        name = _clean_text(raw.get("name"), 40)
        value = _clean_text(raw.get("value"), 200)
        if not name or not value:
            return None
        aliases: list[str] = []
        for alias in raw.get("aliases") or []:
            text = _clean_text(alias, 20)
            if text and text not in aliases:
                aliases.append(text)
            if len(aliases) >= 5:
                break
        return {
            "id": item_id,
            "name": name,
            "value": value,
            "aliases": aliases,
            "turn": _to_int(raw.get("turn")),
            "ref_turn": _to_int(raw.get("ref_turn")),
        }
    if section == "decisions":
        text = _clean_text(raw.get("text"), 120)
        if not text:
            return None
        return {
            "id": item_id,
            "text": text,
            "reason": _clean_text(raw.get("reason"), 120),
            "turn": _to_int(raw.get("turn")),
            "ref_turn": _to_int(raw.get("ref_turn")),
        }
    if section == "dead_ends":
        text = _clean_text(raw.get("text"), 120)
        if not text:
            return None
        return {
            "id": item_id,
            "text": text,
            "why": _clean_text(raw.get("why"), 120),
            "turn": _to_int(raw.get("turn")),
            "ref_turn": _to_int(raw.get("ref_turn")),
        }
    # overrides
    text = _clean_text(raw.get("text"), 120)
    if not text:
        return None
    return {"id": item_id, "text": text, "turn": _to_int(raw.get("turn"))}


def parse_state(raw: Any) -> dict[str, Any]:
    if raw is None:
        return empty_state()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("session state is not valid JSON; reset to empty")
            return empty_state()
    if not isinstance(raw, dict):
        logger.warning("session state is not an object; reset to empty")
        return empty_state()
    version = raw.get("v", STATE_VERSION)
    if _to_int(version, STATE_VERSION) != STATE_VERSION:
        logger.warning("unknown session state version {}; reset to empty", version)
        return empty_state()

    state = empty_state()
    state["seq"] = max(0, _to_int(raw.get("seq")))
    state["updated_turn"] = max(0, _to_int(raw.get("updated_turn")))

    goal = raw.get("goal")
    if isinstance(goal, dict):
        text = _clean_text(goal.get("text"), 200)
        status = goal.get("status") or "active"
        if text and status in GOAL_STATUSES:
            state["goal"] = {
                "text": text,
                "status": status,
                "turn": _to_int(goal.get("turn")),
                "idle_turns": max(0, _to_int(goal.get("idle_turns"))),
            }

    for section in SECTIONS:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in raw.get(section) or []:
            parsed = _parse_item(section, entry)
            if parsed is None or parsed["id"] in seen:
                continue
            seen.add(parsed["id"])
            items.append(parsed)
        items.sort(key=lambda item: _id_num(item["id"]))
        state[section] = items
        if items:
            state["seq"] = max(state["seq"], max(_id_num(item["id"]) for item in items))
    return state


def state_to_json(state: dict[str, Any]) -> str:
    return json.dumps(state, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


# ------------------------------------------------------------------ render
def _ordered(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items or [], key=lambda item: _id_num(item.get("id")))


def _line(content: str, item_id: str, limit: int) -> str:
    tag = f" (#{item_id})"
    room = max(10, limit - len(tag))
    return f"{clip_text(content, room)}{tag}"


def _goal_is_stale(goal: Any) -> bool:
    if not isinstance(goal, dict):
        return False
    if goal.get("status") in ("paused", "done"):
        return True
    return goal.get("status") == "active" and _to_int(goal.get("idle_turns")) >= max(
        1, settings.state_goal_stale_turns
    )


def _render_core(
    state: dict[str, Any], scale: float = 1.0, *, suppress_stale: bool = True
) -> list[str]:
    def limit(name: str) -> int:
        return max(20, int(RENDER_LIMITS[name] * scale))

    lines: list[str] = []

    overrides = _ordered(state.get("overrides") or [])
    if overrides:
        lines.append("本次例外（优先级高于长期画像）：")
        for item in overrides:
            lines.append(f"- {_line(item.get('text'), item['id'], limit('override'))}")

    goal = state.get("goal")
    if isinstance(goal, dict) and goal.get("text"):
        if suppress_stale and _goal_is_stale(goal):
            status = goal.get("status")
            label = "已完成" if status == "done" else "已暂停"
            lines.append(f"旧任务（{label}，不要主动提及）：")
            lines.append(f"- {clip_text(goal['text'], limit('goal'))}")
            if status == "done":
                lines.append("说明：该任务已经完成。")
            elif status == "paused":
                lines.append("说明：该任务已被用户暂停。")
            else:
                lines.append(
                    f"说明：用户已连续 {settings.state_goal_stale_turns} 轮以上未提及该任务。"
                )
            return lines
        label = GOAL_STATUS_LABELS.get(str(goal.get("status")), "进行中")
        lines.append(f"目标：{clip_text(goal['text'], limit('goal'))}（{label}）")

    steps = _ordered(state.get("steps") or [])
    unfinished = [item for item in steps if item.get("status") != "done"]
    completed = [item for item in steps if item.get("status") == "done"]
    if unfinished:
        lines.append("未完成步骤：")
        for item in unfinished:
            content = f"[{item.get('status')}] {item.get('text')}"
            lines.append(f"- {_line(content, item['id'], limit('step'))}")
    if completed:
        lines.append("已完成步骤：")
        for item in completed:
            content = f"[done] {item.get('text')}"
            lines.append(f"- {_line(content, item['id'], limit('step'))}")

    artifacts = _ordered(state.get("artifacts") or [])
    if artifacts:
        lines.append("产物：")
        for item in artifacts:
            handle = clip_text(item.get("handle"), limit("artifact_handle"))
            note = clip_text(item.get("note"), limit("artifact_note"))
            content = f"{item.get('kind')}: {handle}"
            if note:
                content += f"（{note}）"
            lines.append(f"- {_line(content, item['id'], limit('artifact'))}")

    facts = _ordered(state.get("facts") or [])
    if facts:
        lines.append("已确认事实：")
        for item in facts:
            lines.append(f"- {_line(item.get('text'), item['id'], limit('fact'))}")

    entities = _ordered(state.get("entities") or [])
    if entities:
        lines.append("实体绑定：")
        for item in entities:
            content = f"{item.get('name')} = {item.get('value')}"
            aliases = item.get("aliases") or []
            if aliases:
                content += "；别名：" + "、".join(aliases)
            lines.append(f"- {_line(content, item['id'], limit('entity'))}")

    decisions = _ordered(state.get("decisions") or [])
    if decisions:
        lines.append("决策：")
        for item in decisions:
            content = str(item.get("text") or "")
            reason = str(item.get("reason") or "")
            if reason:
                content += f"（理由：{reason}）"
            lines.append(f"- {_line(content, item['id'], limit('decision'))}")

    dead_ends = _ordered(state.get("dead_ends") or [])
    if dead_ends:
        lines.append("死路（不要重试）：")
        for item in dead_ends:
            content = str(item.get("text") or "")
            why = str(item.get("why") or "")
            if why:
                content += f"（原因：{why}）"
            lines.append(f"- {_line(content, item['id'], limit('dead_end'))}")

    return lines


def _render_text(
    state: dict[str, Any], scale: float = 1.0, *, suppress_stale: bool = True
) -> str:
    lines = _render_core(state, scale, suppress_stale=suppress_stale)
    if not lines:
        return ""
    stale = suppress_stale and _goal_is_stale(state.get("goal"))
    return "\n".join([HEADER, *lines, STALE_FOOTER if stale else FOOTER])


def render_state_block(state: dict[str, Any], *, suppress_stale: bool = True) -> str:
    parsed = parse_state(state)
    text = _render_text(parsed, suppress_stale=suppress_stale)
    if text and len(text) > settings.state_inject_max_chars:
        parsed = enforce_budget(
            parsed, settings.state_inject_max_chars, suppress_stale=suppress_stale
        )
        text = _render_text(parsed, suppress_stale=suppress_stale)
    return text


# ------------------------------------------------------------------ budget / eviction
def _is_protected(section: str, item: dict[str, Any]) -> bool:
    if section == "overrides":
        return True
    if section == "steps" and item.get("status") in PROTECTED_STEP_STATUSES:
        return True
    return False


def _evict_key(section: str, item: dict[str, Any]) -> tuple[int, int, int, int, int]:
    ref_turn = _to_int(item.get("ref_turn"))
    turn = _to_int(item.get("turn"))
    is_referenced = 1 if ref_turn > turn else 0
    return (is_referenced, ref_turn, turn, _id_num(item.get("id")), SECTIONS.index(section))


def _apply_count_caps(state: dict[str, Any]) -> None:
    for section, cap in SECTION_CAPS.items():
        items = list(state.get(section) or [])
        if len(items) <= cap:
            continue
        if section == "overrides":
            kept = sorted(items, key=lambda item: (_to_int(item.get("turn")), _id_num(item.get("id"))))
            state[section] = kept[-cap:]
            continue
        protected = [item for item in items if _is_protected(section, item)]
        rest = sorted(
            [item for item in items if not _is_protected(section, item)],
            key=lambda item: _evict_key(section, item),
        )
        keep_rest = max(0, cap - len(protected))
        if len(rest) > keep_rest:
            dropped = rest[: len(rest) - keep_rest]
            for item in dropped:
                logger.info("state evicted: {}", item.get("id"))
            rest = rest[len(rest) - keep_rest :] if keep_rest else []
        state[section] = sorted(protected + rest, key=lambda item: _id_num(item.get("id")))


def _drop_one(state: dict[str, Any]) -> bool:
    candidates: list[tuple[tuple[int, int, int, int, int], str, str]] = []
    for section in SECTIONS:
        for item in state.get(section) or []:
            if _is_protected(section, item):
                continue
            candidates.append((_evict_key(section, item), section, str(item.get("id"))))
    if not candidates:
        return False
    candidates.sort(key=lambda row: row[0])
    _, section, item_id = candidates[0]
    state[section] = [item for item in state[section] if str(item.get("id")) != item_id]
    logger.info("state evicted: {}", item_id)
    return True


def _exceeds(state: dict[str, Any], max_chars: int, *, suppress_stale: bool = True) -> bool:
    text = _render_text(state, suppress_stale=suppress_stale)
    return bool(text) and len(text) > max_chars


def _protected_overflow(
    state: dict[str, Any], max_chars: int, *, suppress_stale: bool = True
) -> None:
    """Last-resort trim when protected entries alone exceed the render budget."""
    logger.warning("state protected overflow: render budget exceeded")
    half: dict[str, int] = {
        "overrides": RENDER_LIMITS["override"] // 2,
        "steps": RENDER_LIMITS["step"] // 2,
    }
    for section, cap in half.items():
        for item in state.get(section) or []:
            if _is_protected(section, item):
                item["text"] = clip_text(item.get("text"), max(20, cap))
    if _exceeds(state, max_chars, suppress_stale=suppress_stale):
        overrides = state.get("overrides") or []
        if len(overrides) > 4:
            state["overrides"] = _ordered(overrides)[-4:]
    guard = 0
    while _exceeds(state, max_chars, suppress_stale=suppress_stale) and guard < 100:
        guard += 1
        todos = [item for item in state.get("steps") or [] if item.get("status") == "todo"]
        if not todos:
            break
        oldest = min(todos, key=lambda item: _evict_key("steps", item))
        state["steps"] = [
            item for item in state["steps"] if item.get("id") != oldest.get("id")
        ]
        logger.info("state evicted: {}", oldest.get("id"))
    goal = state.get("goal")
    if _exceeds(state, max_chars, suppress_stale=suppress_stale) and isinstance(goal, dict):
        goal["text"] = clip_text(goal.get("text"), 60)


def enforce_budget(
    state: dict[str, Any], max_chars: int, *, suppress_stale: bool = True
) -> dict[str, Any]:
    result = parse_state(state)
    _apply_count_caps(result)
    guard = 0
    while _exceeds(result, max_chars, suppress_stale=suppress_stale) and guard < 500:
        guard += 1
        if not _drop_one(result):
            break
    if _exceeds(result, max_chars, suppress_stale=suppress_stale):
        _protected_overflow(result, max_chars, suppress_stale=suppress_stale)
    return result


def trim_json(state: dict[str, Any], max_chars: int) -> dict[str, Any]:
    result = parse_state(state)
    _apply_count_caps(result)
    guard = 0
    while len(state_to_json(result)) > max_chars and guard < 500:
        guard += 1
        if not _drop_one(result):
            break
    # Whole-section degradation, last resort; overrides and goal are never dropped.
    for section in ("dead_ends", "decisions", "artifacts", "facts", "entities", "steps"):
        while len(state_to_json(result)) > max_chars and result.get(section):
            oldest = min(result[section], key=lambda item: _evict_key(section, item))
            result[section] = [
                item for item in result[section] if item.get("id") != oldest.get("id")
            ]
            logger.info("state evicted: {}", oldest.get("id"))
    if len(state_to_json(result)) > max_chars:
        logger.warning("state JSON still over budget after degradation")
    return result


# ------------------------------------------------------------------ merge
_FACT_ORDINAL_RE = re.compile(r"第[一二三四五六七八九十百零\d]+[次遍回轮]")
_FACT_TOKEN_RE = re.compile(r"[0-9a-zA-Z]+")
_FACT_FUZZY_MIN_CHARS = 24
_FACT_FUZZY_RATIO = 0.6


def _fact_key(text: Any) -> str:
    raw = _FACT_ORDINAL_RE.sub("#", str(text or ""))
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]", "", raw).lower()


def _fact_tokens(text: Any) -> set[str]:
    return set(_FACT_TOKEN_RE.findall(str(text or "").lower()))


def _is_duplicate_fact(existing: str, incoming: str) -> bool:
    old_key, new_key = _fact_key(existing), _fact_key(incoming)
    if not old_key or not new_key:
        return False
    if old_key == new_key:
        return True
    if min(len(old_key), len(new_key)) < _FACT_FUZZY_MIN_CHARS:
        return False
    if _fact_tokens(existing) != _fact_tokens(incoming):
        return False
    from difflib import SequenceMatcher

    return SequenceMatcher(None, old_key, new_key).ratio() >= _FACT_FUZZY_RATIO


def merge_state(old: dict[str, Any], patch: StatePatch, turn: int) -> dict[str, Any]:
    merged = deepcopy(old if isinstance(old, dict) else empty_state())
    for section in SECTIONS:
        if not isinstance(merged.get(section), list):
            merged[section] = []
    merged["seq"] = _to_int(merged.get("seq"))

    for section in SECTIONS:
        by_id = {item.get("id"): item for item in merged[section]}
        for incoming in getattr(patch, section):
            item = incoming.model_dump(exclude_none=True)
            iid = str(item.pop("id", "") or "")
            if iid and iid in by_id:
                by_id[iid].update({k: v for k, v in item.items() if v not in ("", [])})
                continue
            if section == "facts":
                duplicate = next(
                    (
                        existing
                        for existing in merged["facts"]
                        if _is_duplicate_fact(existing.get("text", ""), item.get("text", ""))
                    ),
                    None,
                )
                if duplicate is not None:
                    duplicate["text"] = item.get("text") or duplicate.get("text", "")
                    duplicate["ref_turn"] = turn
                    continue
            merged["seq"] += 1
            new_id = f"{PREFIX[section]}{merged['seq']}"
            entry = {
                **SECTION_DEFAULTS[section],
                **item,
                "id": new_id,
                "turn": turn,
                "ref_turn": 0,
            }
            merged[section].append(entry)
            by_id[new_id] = entry

    old_goal = dict(merged.get("goal") or {})
    goal_changed = False
    if patch.goal is not None:
        new_goal = dict(old_goal)
        for key, value in patch.goal.model_dump(exclude_none=True).items():
            if value not in ("",):
                new_goal[key] = value
        if not str(new_goal.get("text") or "").strip():
            new_goal = None
        else:
            new_goal.setdefault("status", "active")
            if new_goal.get("text") != old_goal.get("text"):
                new_goal["turn"] = turn
            goal_changed = new_goal.get("text") != old_goal.get("text") or (
                new_goal.get("status") == "active" and old_goal.get("status") != "active"
            )
        merged["goal"] = new_goal

    goal = merged.get("goal")
    if isinstance(goal, dict):
        if goal.get("status") != "active":
            goal["idle_turns"] = 0
        elif patch.goal_touched or goal_changed:
            goal["idle_turns"] = 0
        else:
            goal["idle_turns"] = _to_int(goal.get("idle_turns")) + 1

    for rid in patch.referenced_ids:
        for section in SECTIONS:
            for item in merged[section]:
                if item.get("id") == rid:
                    item["ref_turn"] = turn

    merged["updated_turn"] = turn
    merged["v"] = STATE_VERSION
    return parse_state(merged)


def close_idle_goal(state: dict[str, Any]) -> dict[str, Any]:
    """Deterministically finish an active goal once no unfinished steps remain."""
    goal = state.get("goal")
    if not isinstance(goal, dict) or goal.get("status") != "active":
        return state
    if any(item.get("status") != "done" for item in state.get("steps") or []):
        return state
    goal["status"] = "done"
    return state


# ------------------------------------------------------------------ transcript / extractor
def _format_route_entry(entry: Any) -> str:
    if not isinstance(entry, dict):
        return ""
    stage = str(entry.get("stage") or "").strip()
    payload = {
        key: value
        for key, value in entry.items()
        if key not in {"stage", "duration_ms", "elapsed_ms"}
    }
    preferred = {
        key: payload[key]
        for key in ("output", "arguments", "structured_output", "status")
        if key in payload
    }
    chosen = preferred or payload
    if not chosen:
        return f"- {stage}" if stage else ""
    return f"- {stage}: {clip_json(chosen, settings.state_extract_result_chars)}"


async def _load_turn_rows(session: Any, session_id: str, user_message_id: int) -> list[Any]:
    return list(
        (
            await session.execute(
                select(Message)
                .where(Message.session_id == session_id, Message.id >= user_message_id)
                .order_by(Message.id.asc())
                .limit(24)
            )
        )
        .scalars()
        .all()
    )


def transcript_from_rows(rows: list[Any]) -> str:
    user_parts: list[str] = []
    assistant_parts: list[str] = []
    tool_lines: list[str] = []
    route_lines: list[str] = []
    route_seen = False

    for row in rows:
        if row.role == "user":
            text = str(row.content or "").strip()
            if text:
                user_parts.append(clip_text(text, 2000))
            continue
        if row.role == "tool" and row.content_type == "json":
            from app.services.sessions import ticket_card_digest

            digest = ticket_card_digest(row.content)
            if digest and len(tool_lines) < settings.state_extract_max_tool_steps:
                tool_lines.append(digest)
            continue
        if row.role != "assistant":
            continue
        assistant_parts.append(str(row.content or ""))
        trace = row.trace if isinstance(row.trace, dict) else {}
        evidence = trace.get("evidence")
        if isinstance(evidence, dict):
            for call in evidence.get("tool_calls") or []:
                if len(tool_lines) >= settings.state_extract_max_tool_steps:
                    break
                if not isinstance(call, dict):
                    continue
                params = clip_json(call.get("params"), settings.state_extract_arg_chars)
                tool_lines.append(f"- {call.get('tool_id') or ''} {params}".strip())
        if not route_seen and isinstance(trace.get("route_trace"), list):
            route_seen = True
            for entry in trace.get("route_trace") or []:
                if len(route_lines) >= 8:
                    break
                line = _format_route_entry(entry)
                if line:
                    route_lines.append(line)

    assistant_text = clip_text("\n".join(part for part in assistant_parts if part), 2000)
    user_text = "\n".join(user_parts) or "（无）"
    tool_text = "\n".join(tool_lines) or "（无）"
    route_text = "\n".join(route_lines) or "（无）"
    return "\n\n".join(
        [
            f"本轮用户消息：\n{user_text}",
            f"本轮助手回复：\n{assistant_text or '（无）'}",
            f"工具调用摘要：\n{tool_text}",
            f"路由摘要：\n{route_text}",
        ]
    )


async def build_turn_transcript(
    session: Any, session_id: str, user_message_id: int
) -> str:
    return transcript_from_rows(await _load_turn_rows(session, session_id, user_message_id))


_TASK_URL_KEYS = frozenset({"url", "video_url", "image_url", "audio_url", "output_url"})


def _short_tool_name(tool_id: Any) -> str:
    return re.sub(r"^ext_[a-z0-9]+_", "", str(tool_id or ""))


def collect_task_handles(rows: list[Any]) -> list[dict[str, Any]]:
    """Async task handles from successful tool outputs, independent of the LLM extractor."""
    handles: dict[str, dict[str, Any]] = {}
    for row in rows:
        if getattr(row, "role", "") != "assistant":
            continue
        trace = row.trace if isinstance(row.trace, dict) else {}
        for entry in trace.get("route_trace") or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("stage") != "react_executor" or entry.get("status") != "ok":
                continue
            output = entry.get("output")
            if isinstance(output, str):
                try:
                    output = json.loads(output)
                except (TypeError, ValueError):
                    continue
            if not isinstance(output, dict):
                continue
            task_id = str(output.get("task_id") or "").strip()
            if not task_id:
                continue
            urls = [
                str(value)
                for key, value in output.items()
                if isinstance(value, str)
                and value.startswith(("http://", "https://"))
                and (key in _TASK_URL_KEYS or key.endswith("_url"))
            ]
            handles[task_id] = {
                "task_id": task_id,
                "task_status": str(output.get("task_status") or "").strip(),
                "tool_id": str(entry.get("tool_id") or ""),
                "urls": urls[:3],
            }
    return list(handles.values())


def merge_task_handles(
    state: dict[str, Any], handles: list[dict[str, Any]], turn: int
) -> dict[str, Any]:
    merged = deepcopy(state if isinstance(state, dict) else empty_state())
    artifacts = merged.setdefault("artifacts", [])
    by_handle = {str(item.get("handle") or ""): item for item in artifacts}
    seq = _to_int(merged.get("seq"))

    def upsert(kind: str, handle: str, note: str) -> None:
        nonlocal seq
        existing = by_handle.get(handle)
        if existing is not None:
            existing["note"] = note
            existing["ref_turn"] = turn
            return
        seq += 1
        entry = {
            "id": f"a{seq}",
            "kind": kind,
            "handle": handle,
            "note": note,
            "turn": turn,
            "ref_turn": 0,
        }
        artifacts.append(entry)
        by_handle[handle] = entry

    for handle in handles:
        task_id = str(handle.get("task_id") or "")
        if not task_id:
            continue
        tool = _short_tool_name(handle.get("tool_id"))
        status = str(handle.get("task_status") or "").strip() or "未知"
        upsert("record", task_id, _clean_text(f"{tool} 异步任务，状态 {status}", 120))
        for url in handle.get("urls") or []:
            upsert("url", str(url), _clean_text(f"{tool} 任务产物（{task_id[:8]}）", 120))
    merged["seq"] = seq
    merged["updated_turn"] = turn
    return parse_state(merged)


def _old_state_text(state: dict[str, Any]) -> str:
    # 抽取器需要完整状态来做增量合并；暂停渲染只服务 planner/finalizer 注入。
    block = render_state_block(state, suppress_stale=False)
    if not block:
        return ""
    for fixed in (HEADER, FOOTER):
        block = block.replace(f"{fixed}\n", "").replace(f"\n{fixed}", "").replace(fixed, "")
    return clip_text(block.strip(), settings.state_extract_old_state_chars)


async def extract_session_state(
    session_id: str,
    user_message_id: int,
    *,
    model_factory: Any = get_chat_model,
) -> None:
    try:
        async with _session_lock(session_id):
            async with SessionLocal() as db:
                chat_session = await db.get(ChatSession, session_id)
                if chat_session is None or not chat_session.scenario_id:
                    return
                user_id = chat_session.user_id or ""
                scenario_id = chat_session.scenario_id
                old_state = parse_state(chat_session.state_json)
                if _to_int(old_state.get("updated_turn")) >= int(user_message_id):
                    return
                rows = await _load_turn_rows(db, session_id, user_message_id)

            transcript = transcript_from_rows(rows)
            handles = collect_task_handles(rows)
            patch: StatePatch | None = None
            try:
                model = model_factory(
                    call_point="state_extractor",
                    scenario_id=scenario_id,
                    temperature=0,
                )
                structured = model.with_structured_output(StatePatch, method="json_mode")
                payload = [
                    SystemMessage(content=STATE_EXTRACT_SYSTEM),
                    HumanMessage(
                        content=(
                            f"旧状态：\n{_old_state_text(old_state) or '（无）'}\n\n{transcript}"
                        )
                    ),
                ]
                raw = await asyncio.wait_for(
                    structured.ainvoke(payload),
                    timeout=settings.state_extract_timeout_seconds,
                )
                patch = raw if isinstance(raw, StatePatch) else StatePatch.model_validate(raw)
            except Exception as exc:  # noqa: BLE001 - LLM extraction degrades; handles still persist
                logger.warning(
                    "state extract failed: session_id={} err={}",
                    session_id,
                    str(exc)[:160],
                )

            async with SessionLocal() as db:
                chat_session = await db.get(ChatSession, session_id)
                if chat_session is None:
                    return
                latest = parse_state(chat_session.state_json)
                if _to_int(latest.get("updated_turn")) >= int(user_message_id):
                    return
                new_state = (
                    merge_state(latest, patch, int(user_message_id))
                    if patch is not None
                    else deepcopy(latest)
                )
                if handles:
                    new_state = merge_task_handles(new_state, handles, int(user_message_id))
                new_state = close_idle_goal(new_state)
                if patch is None and not handles and new_state == latest:
                    return
                new_state = trim_json(new_state, settings.state_json_max_chars)
                await db.execute(
                    update(ChatSession)
                    .where(ChatSession.id == session_id)
                    .values(state_json=new_state)
                )
                await db.commit()

            if user_id and patch is not None and patch.observations:
                from app.services.user_memory import record_candidate_observations

                await record_candidate_observations(
                    user_id,
                    [item.model_dump() for item in patch.observations],
                    session_id=session_id,
                    user_message_id=int(user_message_id),
                )
    except Exception as exc:  # noqa: BLE001 - background task must never bubble up
        logger.warning(
            "state extract failed: session_id={} err={}",
            session_id,
            str(exc)[:200],
        )


async def sync_ticket_state(session_id: str, card: dict[str, Any], message_id: int) -> None:
    """确认/结果卡片存证确定性同步为系统事实，不经过 LLM 抽取器。

    按 batch 短码标记查找既有事实原地更新，避免重复插入堆积；
    只动 facts，不越权修改 LLM 管理的 goal/steps。
    """
    stage = card.get("stage")
    if stage not in {"confirmed", "result"}:
        return
    batch = str(card.get("batch_id") or "").strip()
    if not batch:
        return
    short = batch[:8]
    marker = f"batch={short}"
    trains = "、".join(
        str(t.get("train_code") or "")
        for t in card.get("trains") or []
        if isinstance(t, dict)
    )
    dates = "、".join(str(d) for d in card.get("travel_dates") or [])
    if stage == "confirmed":
        text = f"购票任务({marker}，{trains} {dates})已确认，App 自动执行，结果以结果存证为准"
    else:
        label = {"success": "成功", "failed": "失败", "pending": "待处理", "cancelled": "取消"}.get(
            str(card.get("status")), str(card.get("status"))
        )
        summary = clip_text(str(card.get("summary") or "").strip(), 60)
        text = f"购票任务({marker})执行{label}"
        if summary:
            text += f"：{summary}"
        text += "；用户要求重建时应重新生成卡片"
    text = clip_text(text, 120)
    async with _session_lock(session_id):
        async with SessionLocal() as db:
            chat_session = await db.get(ChatSession, session_id)
            if chat_session is None:
                return
            state = parse_state(chat_session.state_json)
            facts = state.setdefault("facts", [])
            existing = next(
                (f for f in facts if marker in str(f.get("text") or "")), None
            )
            if existing is not None:
                if existing.get("text") == text:
                    return
                existing["text"] = text
                existing["ref_turn"] = int(message_id)
            else:
                facts.append(
                    {
                        "id": f"tk-{short}",
                        "text": text,
                        "turn": int(message_id),
                        "ref_turn": 0,
                    }
                )
            state["updated_turn"] = max(
                _to_int(state.get("updated_turn")), int(message_id)
            )
            state = trim_json(state, settings.state_json_max_chars)
            await db.execute(
                update(ChatSession)
                .where(ChatSession.id == session_id)
                .values(state_json=state)
            )
            await db.commit()