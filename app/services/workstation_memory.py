"""Workstation long-term memory: ingest, list, and manual CRUD.

Workstation memory reuses the App-side extraction/merge/compression pipeline but
is isolated by ``scope='workstation'`` on the shared tables. The snapshot lives
in ``oh_end_user.workstation_profile`` so the App's ``profile`` is never touched.
"""

from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ServiceError
from app.core.llm import get_chat_model
from app.models.base import utcnow
from app.models.end_user import EndUser, EndUserMemory, EndUserMemoryExtraction
from app.services.user_memory import (
    CONFIDENCE_THRESHOLD,
    PROFILE_COMPRESS_AT,
    PROFILE_ITEM_CAP,
    PROFILE_ITEM_MAX,
    PROFILE_MAX,
    SENSITIVE_CATEGORIES,
    MemoryCandidate,
    ProfileMergeResult,
    apply_profile_ops,
    clean_memory_content,
    compress_profile,
    load_active_items,
    plan_profile_merges,
    render_items_text,
    render_profile,
)

SCOPE = "workstation"
ITEM_CATEGORIES = {"none", *SENSITIVE_CATEGORIES}

# Fixed ledger placeholder for human edits; NULL message id keeps these rows
# from colliding with each other (MySQL unique indexes ignore NULL columns).
MANUAL_SESSION_ID = "manual"


def _model_client() -> Any:
    """Profile-extraction model; empty scenario falls back to the env default."""
    return get_chat_model(call_point="profile_extractor", scenario_id="", temperature=0)


def _item_payload(item: EndUserMemory) -> dict[str, Any]:
    return {
        "id": item.id,
        "content": item.content,
        "manual": bool(item.manual),
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def _snapshot(user: EndUser, items: list[EndUserMemory]) -> dict[str, Any]:
    profile_text = render_items_text(items) or (user.workstation_profile or "")
    updated_at = user.updated_at
    if items:
        updated_at = max(updated_at, max(item.updated_at for item in items))
    return {
        "user_id": user.id,
        "profile_text": profile_text,
        "items": [_item_payload(item) for item in items],
        "updated_at": updated_at,
    }


def _validate_content(content: str) -> str:
    text = (content or "").strip()
    if not text:
        raise ServiceError("memory content is required", 400)
    if len(text) > PROFILE_ITEM_MAX:
        raise ServiceError(f"memory content must be at most {PROFILE_ITEM_MAX} characters", 400)
    return text


def _validate_category(category: str) -> str:
    value = (category or "none").strip() or "none"
    if value not in ITEM_CATEGORIES:
        raise ServiceError("invalid memory category", 400)
    return value


def _looks_like_echo(content: str) -> bool:
    """Reject candidates that contain the injected memory header/footer.

    The workstation plugin already strips its own preamble, but a stale or
    third-party client could still echo the block back; keeping it out of the
    store breaks the self-reinforcing loop on the backend side too.
    """
    markers = ("以下为长期记忆", "以下是用户的长期记忆", "以上为长期记忆")
    return any(marker in content for marker in markers)


def _filter_candidates(raw: list[Any]) -> list[MemoryCandidate]:
    """Self-contained candidate validation for the workstation pipeline."""
    accepted: list[MemoryCandidate] = []
    for entry in raw:
        raw_content = (getattr(entry, "content", "") or "").strip()
        if not raw_content or len(raw_content) > PROFILE_ITEM_MAX:
            continue
        content = clean_memory_content(raw_content)
        if not content:
            continue
        if _looks_like_echo(content):
            continue
        if float(getattr(entry, "confidence", 0) or 0) < CONFIDENCE_THRESHOLD:
            continue
        category = getattr(entry, "category", "none") or "none"
        if category not in ITEM_CATEGORIES:
            category = "none"
        accepted.append(
            MemoryCandidate(
                target="profile",
                content=content,
                category=category,
                confidence=float(getattr(entry, "confidence", 1.0) or 1.0),
            )
        )
    return accepted


async def _claim(
    db: AsyncSession, user_id: str, session_id: str, turn: int
) -> EndUserMemoryExtraction | None:
    """Insert the pending ledger row; ``None`` means this turn already landed."""
    row = EndUserMemoryExtraction(
        user_id=user_id,
        scope=SCOPE,
        session_id=session_id,
        user_message_id=turn,
        manual=False,
        status="pending",
    )
    try:
        async with db.begin_nested():
            db.add(row)
    except IntegrityError:
        return None
    return row


def _manual_ledger(
    db: AsyncSession,
    user_id: str,
    *,
    ops_count: int,
    detail: dict[str, Any],
) -> None:
    db.add(
        EndUserMemoryExtraction(
            user_id=user_id,
            scope=SCOPE,
            session_id=MANUAL_SESSION_ID,
            user_message_id=None,
            manual=True,
            status="ok",
            ops_count=int(ops_count),
            detail=detail,
        )
    )


async def list_memory(db: AsyncSession, user: EndUser) -> dict[str, Any]:
    items = await load_active_items(db, user.id, scope=SCOPE)
    return _snapshot(user, items)


async def ingest_candidates(
    db: AsyncSession,
    user: EndUser,
    *,
    session_id: str,
    turn: int | None,
    candidates: list[Any],
    context_digest: str = "",
) -> dict[str, Any]:
    if not settings.memory_extraction_enabled:
        items = await load_active_items(db, user.id, scope=SCOPE)
        return {"accepted": False, "duplicated": False, "ops_count": 0, **_snapshot(user, items)}

    filtered = _filter_candidates(candidates)
    if not filtered:
        items = await load_active_items(db, user.id, scope=SCOPE)
        return {"accepted": False, "duplicated": False, "ops_count": 0, **_snapshot(user, items)}

    session_key = (session_id or "").strip() or "unknown"
    turn_key = int(turn) if turn is not None else 0
    ledger = await _claim(db, user.id, session_key[:36], turn_key)
    if ledger is None:
        items = await load_active_items(db, user.id, scope=SCOPE)
        return {"accepted": False, "duplicated": True, "ops_count": 0, **_snapshot(user, items)}

    digest = (context_digest or "").strip()[: settings.workstation_memory_context_max_chars]
    source = {
        "agent_id": None,
        "scenario_id": SCOPE,
        "session_id": session_key,
        "message_id": turn_key,
    }
    from app.services import memory_dedup
    from app.services.memory_tasks import user_lock

    async with user_lock(user.id):
        try:
            snapshot = await load_active_items(db, user.id, scope=SCOPE)
            model = _model_client()
            deadline = (
                asyncio.get_running_loop().time()
                + max(1.0, float(settings.memory_extract_timeout_seconds))
            )
            snapshot_ids = [item.id for item in snapshot]
            # Semantic gate first: embeddings recall near-duplicates and an LLM
            # relation judge decides duplicate/merge/distinct before the merge
            # plan runs (character similarity alone misses Chinese paraphrases).
            try:
                semantic_ops = await asyncio.wait_for(
                    memory_dedup.plan_semantic_candidate_ops(
                        model, snapshot, filtered, deadline=deadline
                    ),
                    timeout=max(1.0, deadline - asyncio.get_running_loop().time()),
                )
            except TimeoutError:
                semantic_ops = []
            # Same deadline as the App pipeline: a hung merge model must not stall
            # the ingest. A timeout degrades to an empty plan, which the apply step
            # then handles via the deterministic add/dedup path.
            try:
                merge = await asyncio.wait_for(
                    plan_profile_merges(model, snapshot, filtered),
                    timeout=max(1.0, deadline - asyncio.get_running_loop().time()),
                )
            except TimeoutError:
                merge = ProfileMergeResult(ops=[])
            # Re-read before writing: if another writer changed the active set
            # while we were waiting on the model, redo the decisions against the
            # current snapshot instead of appending on top of a stale view.
            # (No row lock here: LLM calls must not hold DB locks.)
            current = await load_active_items(db, user.id, scope=SCOPE)
            if [item.id for item in current] != snapshot_ids:
                snapshot = current
                semantic_ops = await memory_dedup.plan_semantic_candidate_ops(
                    model, snapshot, filtered, deadline=deadline
                )
                merge = await plan_profile_merges(model, snapshot, filtered)
            applied = apply_profile_ops(
                db,
                user,
                snapshot,
                merge,
                filtered,
                source,
                scope=SCOPE,
                manual=False,
                semantic_ops=semantic_ops,
            )
            await db.flush()
            active = await load_active_items(db, user.id, scope=SCOPE)
            render_profile(user, active, scope=SCOPE)
            dedup_decisions: list[dict[str, Any]] = []
            audit_focus_ids = {
                str(op.get("id"))
                for op in applied
                if op.get("op") in ("add", "merge", "dedup") and op.get("id")
            }
            if settings.memory_dedup_audit_enabled and audit_focus_ids:
                dedup_decisions = await memory_dedup.plan_item_dedup(
                    active, model, deadline=deadline, focus_ids=audit_focus_ids
                )
            dedup_applied: list[dict[str, Any]] = []
            if dedup_decisions:
                dedup_applied = memory_dedup.apply_item_dedup(active, dedup_decisions)
                if dedup_applied:
                    await db.flush()
                    active = await load_active_items(db, user.id, scope=SCOPE)
                    if active:
                        from app.services.user_memory import _renumber

                        _renumber(active)
                    render_profile(user, active, scope=SCOPE)
            text = render_items_text(active)
            if len(text) > PROFILE_COMPRESS_AT or len(active) > PROFILE_ITEM_CAP:
                await compress_profile(db, user, model, deadline=deadline, scope=SCOPE)
                active = await load_active_items(db, user.id, scope=SCOPE)

            ops_count = sum(1 for item in applied if item.get("op") != "noop")
            ledger.status = "ok"
            ledger.ops_count = ops_count
            ledger.detail = {
                "candidates": [item.model_dump() for item in filtered],
                "applied": applied,
                "semantic": [op.model_dump() for op in semantic_ops],
                "dedup": dedup_applied,
                "contextDigest": digest,
            }
            await db.commit()
            return {"accepted": True, "duplicated": False, "ops_count": ops_count, **_snapshot(user, active)}
        except Exception as exc:  # noqa: BLE001 - report, keep the API contract stable
            await db.rollback()
            logger.warning("workstation memory ingest failed: {}", str(exc)[:300])
            raise ServiceError("memory ingest failed", 500) from exc


async def upsert_item(
    db: AsyncSession,
    user: EndUser,
    *,
    content: str,
    category: str = "none",
    memory_id: str | None = None,
) -> dict[str, Any]:
    text = _validate_content(content)
    category_value = _validate_category(category)
    mode = "add"
    if memory_id:
        item = await db.get(EndUserMemory, memory_id)
        if (
            item is None
            or item.user_id != user.id
            or item.scope != SCOPE
            or item.status != "active"
        ):
            raise ServiceError("memory item not found", 404)
        item.content = text[:PROFILE_ITEM_MAX]
        item.category = category_value
        item.manual = True
        item.updated_at = utcnow()
        mode = "edit"
    else:
        max_sort = (
            await db.execute(
                select(func.max(EndUserMemory.sort_order)).where(
                    EndUserMemory.user_id == user.id,
                    EndUserMemory.scope == SCOPE,
                    EndUserMemory.status == "active",
                )
            )
        ).scalar()
        item = EndUserMemory(
            user_id=user.id,
            content=text[:PROFILE_ITEM_MAX],
            category=category_value,
            status="active",
            scope=SCOPE,
            manual=True,
            sort_order=int(max_sort or 0) + 1,
        )
        db.add(item)
    await db.flush()

    active = await load_active_items(db, user.id, scope=SCOPE)
    rendered = render_items_text(active)
    if len(active) > PROFILE_ITEM_CAP or len(rendered) > PROFILE_MAX:
        # Manual edits never auto-evict: roll back and let the user delete first.
        raise ServiceError("memory limit reached", 400)
    render_profile(user, active, scope=SCOPE)
    _manual_ledger(
        db,
        user.id,
        ops_count=1,
        detail={"manual": True, "op": "upsert", "mode": mode, "item_id": item.id},
    )
    await db.commit()
    return {"item": _item_payload(item), **_snapshot(user, await load_active_items(db, user.id, scope=SCOPE))}


async def delete_item(db: AsyncSession, user: EndUser, memory_id: str) -> dict[str, Any]:
    item = await db.get(EndUserMemory, memory_id)
    if (
        item is None
        or item.user_id != user.id
        or item.scope != SCOPE
        or item.status == "merged"
    ):
        raise ServiceError("memory item not found", 404)
    deleted = item.status != "deleted"
    if deleted:
        item.status = "deleted"
        item.updated_at = utcnow()
        render_profile(
            user,
            await load_active_items(db, user.id, scope=SCOPE),
            scope=SCOPE,
        )
        _manual_ledger(
            db,
            user.id,
            ops_count=1,
            detail={"manual": True, "op": "delete", "item_id": item.id},
        )
        await db.commit()
    items = await load_active_items(db, user.id, scope=SCOPE)
    return {"deleted": deleted, "memory_id": item.id, **_snapshot(user, items)}


async def clear(db: AsyncSession, user: EndUser) -> dict[str, Any]:
    active = await load_active_items(db, user.id, scope=SCOPE)
    for item in active:
        item.status = "deleted"
        item.updated_at = utcnow()
    user.workstation_profile = ""
    _manual_ledger(
        db,
        user.id,
        ops_count=len(active),
        detail={"manual": True, "op": "clear", "removed": len(active)},
    )
    await db.commit()
    return _snapshot(user, [])


async def manual_ledger_count(db: AsyncSession, user_id: str) -> int:
    """Test helper: how many human-edit ledger rows this user has produced."""
    return int(
        (
            await db.execute(
                select(func.count(EndUserMemoryExtraction.id)).where(
                    EndUserMemoryExtraction.user_id == user_id,
                    EndUserMemoryExtraction.scope == SCOPE,
                    EndUserMemoryExtraction.manual.is_(True),
                )
            )
        ).scalar_one()
    )