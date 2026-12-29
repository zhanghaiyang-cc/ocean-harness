"""Semantic near-duplicate gate for user memory entries.

Character-level similarity cannot separate a paraphrase from a contradiction in
Chinese: "每周训练5天，每次约1小时…" vs "每天练约1小时、每周练5天" scores 0.31
while "用中文回答" vs "用英文回答" scores 0.89. Embeddings cheaply recall
suspect pairs (a paraphrase lands near 0.76+); an LLM relation judge then
decides duplicate / merge / distinct before anything is written. When no
embedding model is configured the gate degrades to lexical recall only.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from typing import Any

from langchain_core.messages import HumanMessage
from loguru import logger

from app.core import llm_registry
from app.core.config import settings
from app.core.embedding import embed_texts
from app.models.base import utcnow
from app.models.end_user import EndUserMemory
from app.services.user_memory import (
    MEMORY_RELATION_SYSTEM_PROMPT,
    PROFILE_ITEM_MAX,
    SENSITIVE_CATEGORIES,
    MemoryCandidate,
    MemoryRelation,
    ProfileMergeOp,
    _loose_key,
    _order_key,
    _ratio,
    _structured_json,
    clean_memory_content,
)

# Lexical floor when no embedding model is available: a candidate must be
# nearly identical before we spend an LLM call on it.
_LEXICAL_RECALL = 0.6
_LEXICAL_AUDIT = 0.6


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=False))
    na = math.sqrt(sum(a * a for a in left))
    nb = math.sqrt(sum(b * b for b in right))
    return dot / (na * nb) if na and nb else 0.0


def _lexical_ratio(left: str, right: str) -> float:
    return _ratio(_loose_key(left), _loose_key(right))


async def embed_texts_for_memory(texts: list[str]) -> list[list[float]] | None:
    """Embed memory lines with the configured default embedding model.

    Returns ``None`` (and the gate falls back to lexical recall) when the
    feature is disabled, no embedding model is configured, or the call fails.
    """
    if not texts or not settings.memory_embedding_gate_enabled:
        return None
    try:
        resolved = llm_registry.resolve_embedding_default()
    except Exception as exc:  # noqa: BLE001 - registry failure must not break ingest
        logger.warning("memory embedding resolve failed: {}", str(exc)[:200])
        return None
    if resolved is None:
        return None
    try:
        vectors = await embed_texts(
            base_url=resolved.base_url,
            api_key=resolved.api_key,
            model=resolved.model_name,
            texts=texts,
            batch_size=max(1, len(texts)),
            protocol=resolved.embedding_protocol or llm_registry.EMBEDDING_PROTOCOL_OPENAI,
        )
    except Exception as exc:  # noqa: BLE001 - gate degrades to lexical only
        logger.warning("memory embedding recall failed: {}", str(exc)[:200])
        return None
    return vectors if len(vectors) == len(texts) else None


def _remaining(deadline: float | None) -> float:
    if deadline is None:
        return max(1.0, float(settings.memory_extract_timeout_seconds))
    return max(1.0, deadline - asyncio.get_running_loop().time())


async def judge_relation(
    model: Any, left: str, right: str, *, deadline: float | None = None
) -> MemoryRelation:
    """Ask the model whether two memory lines express the same fact."""
    prompt = (
        f"已有记忆（E）：\n{left}\n\n"
        f"新记忆（N）：\n{right}\n\n"
        "请输出 MemoryRelation JSON。"
    )
    try:
        result = await asyncio.wait_for(
            _structured_json(model, MemoryRelation).ainvoke(
                [
                    HumanMessage(content=MEMORY_RELATION_SYSTEM_PROMPT),
                    HumanMessage(content=prompt),
                ]
            ),
            timeout=_remaining(deadline),
        )
    except TimeoutError:
        return MemoryRelation()
    except Exception as exc:  # noqa: BLE001 - judge failure means "leave it alone"
        logger.warning("memory relation judge failed: {}", str(exc)[:200])
        return MemoryRelation()
    return result if isinstance(result, MemoryRelation) else MemoryRelation()


def _pair_score(
    left: str,
    right: str,
    left_vec: Sequence[float] | None,
    right_vec: Sequence[float] | None,
) -> float:
    lexical = _lexical_ratio(left, right)
    if left_vec is not None and right_vec is not None:
        return max(_cosine(left_vec, right_vec), lexical)
    return lexical


async def plan_semantic_candidate_ops(
    model: Any,
    existing: Sequence[EndUserMemory],
    candidates: Sequence[MemoryCandidate],
    *,
    deadline: float | None = None,
) -> list[ProfileMergeOp]:
    """Recall near-duplicate pairs for incoming candidates and decide them.

    Returns ``candidate_index``-anchored merge/noop ops to be merged into the
    normal profile-merge result. Pairs the judge calls ``distinct`` are left to
    the merge plan untouched.
    """
    if not candidates or not settings.memory_embedding_gate_enabled:
        return []
    candidate_texts = [clean_memory_content(item.content) for item in candidates]
    existing_texts = [clean_memory_content(item.content) for item in existing]
    vectors = await embed_texts_for_memory(candidate_texts + existing_texts)
    if vectors is not None and len(vectors) != len(candidate_texts) + len(existing_texts):
        vectors = None
    cand_vecs: list[Sequence[float] | None] = (
        list(vectors[: len(candidate_texts)]) if vectors else [None] * len(candidate_texts)
    )
    existing_vecs: list[Sequence[float] | None] = (
        list(vectors[len(candidate_texts) :]) if vectors else [None] * len(existing_texts)
    )
    recall = (
        settings.memory_dedup_recall_threshold
        if vectors is not None
        else _LEXICAL_RECALL
    )

    suspects: list[tuple[float, int, str]] = []
    for ci, ctext in enumerate(candidate_texts):
        best_id, best_score = "", 0.0
        for ei, item in enumerate(existing):
            score = _pair_score(ctext, existing_texts[ei], cand_vecs[ci], existing_vecs[ei])
            if score > best_score:
                best_score, best_id = score, item.id
        if best_id and best_score >= recall:
            suspects.append((best_score, ci, best_id))
    for ci in range(1, len(candidate_texts)):
        best_index, best_score = -1, 0.0
        for pi in range(ci):
            score = _pair_score(
                candidate_texts[ci], candidate_texts[pi], cand_vecs[ci], cand_vecs[pi]
            )
            if score > best_score:
                best_score, best_index = score, pi
        if best_index >= 0 and best_score >= recall:
            suspects.append((best_score, ci, f"candidate:{best_index}"))
    if not suspects:
        return []

    suspects.sort(key=lambda entry: entry[0], reverse=True)
    max_pairs = max(1, int(settings.memory_dedup_max_pairs))
    text_by_ref = {f"candidate:{index}": text for index, text in enumerate(candidate_texts)}
    text_by_ref.update({item.id: text for item, text in zip(existing, existing_texts, strict=False)})
    category_by_ref = {
        item.id: (item.category or "none") for item in existing
    }
    for index, candidate in enumerate(candidates):
        category_by_ref[f"candidate:{index}"] = candidate.category or "none"

    ops: list[ProfileMergeOp] = []
    chosen: set[int] = set()
    for _score, ci, target_ref in suspects[:max_pairs]:
        if ci in chosen:
            continue
        relation = await judge_relation(
            model, text_by_ref[target_ref], candidate_texts[ci], deadline=deadline
        )
        if relation.decision == "duplicate":
            ops.append(
                ProfileMergeOp(op="noop", candidate_index=ci, item_id=target_ref)
            )
            chosen.add(ci)
            continue
        if relation.decision == "merge":
            merged = clean_memory_content(relation.content)[:PROFILE_ITEM_MAX]
            if merged:
                category = category_by_ref.get(target_ref) or "none"
                ops.append(
                    ProfileMergeOp(
                        op="merge",
                        candidate_index=ci,
                        item_id=target_ref,
                        content=merged,
                        category=category if category in SENSITIVE_CATEGORIES else "none",
                    )
                )
                chosen.add(ci)
                continue
            ops.append(
                ProfileMergeOp(op="noop", candidate_index=ci, item_id=target_ref)
            )
            chosen.add(ci)
    return ops


# ------------------------------------------------------------------ active audit
async def find_suspect_item_pairs(
    items: Sequence[EndUserMemory],
    *,
    threshold: float | None = None,
    focus_ids: set[str] | None = None,
) -> list[tuple[float, int, int]]:
    """Return (score, left_index, right_index) pairs likely to restate each other.

    ``focus_ids`` restricts the check to pairs touching newly written items, so
    a post-ingest audit only re-judges what this ingest could have duplicated
    instead of paying LLM calls for unrelated (already judged) pairs every turn.
    """
    if len(items) < 2:
        return []
    texts = [clean_memory_content(item.content) for item in items]
    vectors = await embed_texts_for_memory(texts)
    limit = (
        threshold
        if threshold is not None
        else (
            settings.memory_dedup_audit_threshold
            if vectors is not None
            else _LEXICAL_AUDIT
        )
    )
    pairs: list[tuple[float, int, int]] = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if (
                focus_ids is not None
                and items[i].id not in focus_ids
                and items[j].id not in focus_ids
            ):
                continue
            score = _pair_score(
                texts[i],
                texts[j],
                vectors[i] if vectors else None,
                vectors[j] if vectors else None,
            )
            if score >= limit:
                pairs.append((score, i, j))
    pairs.sort(key=lambda entry: entry[0], reverse=True)
    return pairs


def _pick_keeper(left: EndUserMemory, right: EndUserMemory) -> tuple[EndUserMemory, EndUserMemory]:
    if bool(left.manual) != bool(right.manual):
        return (left, right) if left.manual else (right, left)
    return (left, right) if _order_key(left) <= _order_key(right) else (right, left)


async def plan_item_dedup(
    items: Sequence[EndUserMemory],
    model: Any,
    *,
    deadline: float | None = None,
    threshold: float | None = None,
    max_pairs: int | None = None,
    focus_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Decide which active items restate each other (LLM judged, not applied)."""
    active = [item for item in items if item.status == "active"]
    pairs = await find_suspect_item_pairs(active, threshold=threshold, focus_ids=focus_ids)
    if not pairs:
        return []
    limit = max(1, int(max_pairs or settings.memory_dedup_max_pairs))
    retired: set[str] = set()
    decisions: list[dict[str, Any]] = []
    for score, i, j in pairs[:limit]:
        left, right = active[i], active[j]
        if left.id in retired or right.id in retired:
            continue
        keep, other = _pick_keeper(left, right)
        relation = await judge_relation(model, keep.content, other.content, deadline=deadline)
        if relation.decision == "distinct":
            continue
        merged = (
            clean_memory_content(relation.content)[:PROFILE_ITEM_MAX]
            if relation.decision == "merge"
            else ""
        )
        retired.add(other.id)
        decisions.append(
            {
                "keep_id": keep.id,
                "merge_ids": [other.id],
                "content": merged,
                "decision": relation.decision,
                "score": round(score, 4),
            }
        )
    return decisions


def apply_item_dedup(
    active: Sequence[EndUserMemory], decisions: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    by_id = {item.id: item for item in active if item.status == "active"}
    applied: list[dict[str, Any]] = []
    for decision in decisions:
        keep = by_id.get(str(decision.get("keep_id") or ""))
        if keep is None:
            continue
        merged_ids = [str(mid) for mid in decision.get("merge_ids") or [] if mid in by_id]
        if not merged_ids:
            continue
        content = str(decision.get("content") or "").strip()
        if content:
            keep.content = content[:PROFILE_ITEM_MAX]
        keep.updated_at = utcnow()
        for merge_id in merged_ids:
            other = by_id[merge_id]
            other.status = "merged"
            other.merged_into_id = keep.id
            other.updated_at = utcnow()
        applied.append(
            {
                "op": "dedup_merge",
                "keep_id": keep.id,
                "merged_ids": merged_ids,
                "content": keep.content,
                "decision": decision.get("decision", ""),
            }
        )
    return applied
