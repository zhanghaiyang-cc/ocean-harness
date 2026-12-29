"""In-process runner for knowledge base ingestion jobs.

上传与重建索引都在请求内完成校验，耗时的解析/向量化交给这里的后台任务；进度逐批写回
``oh_kb_file``，由管理后台轮询读取。同一知识库的任务用进程内锁串行化（本服务单进程部署）。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Coroutine
from typing import Any

from loguru import logger
from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.usage import begin_request_scope, end_request_scope, flush_scope_safely
from app.models.knowledge import KbFile, KnowledgeBase
from app.services.knowledge import (
    IN_FLIGHT_STATUSES,
    REINDEX_FAILED,
    REINDEX_PROCESSING,
    STATUS_FAILED,
    KnowledgeService,
    error_text,
)

_RESTART_MESSAGE = "服务重启导致处理中断，请点击重试"

_locks: dict[str, asyncio.Lock] = {}
_tasks: set[asyncio.Task[Any]] = set()


def _lock_for(kb_id: str) -> asyncio.Lock:
    lock = _locks.get(kb_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[kb_id] = lock
    return lock


def _spawn(coroutine: Coroutine[Any, Any, Any], name: str) -> None:
    task = asyncio.create_task(coroutine, name=name)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def schedule_file(kb_id: str, file_id: str) -> None:
    _spawn(_process_file_job(kb_id, file_id), f"kb-file:{file_id}")


def schedule_reindex(kb_id: str) -> None:
    _spawn(_reindex_job(kb_id), f"kb-reindex:{kb_id}")


async def _process_file_job(kb_id: str, file_id: str) -> None:
    started = time.monotonic()
    scope, scope_token = begin_request_scope(
        request_id=uuid.uuid4().hex,
        pipeline="knowledge_ingest",
        action="ingest",
    )
    try:
        async with _lock_for(kb_id):
            try:
                async with SessionLocal() as session:
                    await KnowledgeService(session).process_file(kb_id, file_id)
            except Exception as exc:  # noqa: BLE001 - job failures are recorded, not raised
                if scope is not None:
                    scope.status = "error"
                    scope.error = error_text(exc)[:500]
                logger.warning("[kb_job] file {} failed: {}", file_id, error_text(exc))
                await mark_file_failed(file_id, error_text(exc))
    finally:
        async with SessionLocal() as session:
            await flush_scope_safely(
                session, scope, duration_ms=int((time.monotonic() - started) * 1000)
            )
        end_request_scope(scope_token)


async def _reindex_job(kb_id: str) -> None:
    started = time.monotonic()
    scope, scope_token = begin_request_scope(
        request_id=uuid.uuid4().hex,
        pipeline="knowledge_ingest",
        action="reindex",
    )
    try:
        async with _lock_for(kb_id):
            try:
                async with SessionLocal() as session:
                    await KnowledgeService(session).run_reindex(kb_id)
            except Exception as exc:  # noqa: BLE001 - run_reindex already recorded the failure
                if scope is not None:
                    scope.status = "error"
                    scope.error = error_text(exc)[:500]
                logger.warning("[kb_job] reindex {} failed: {}", kb_id, error_text(exc))
    finally:
        async with SessionLocal() as session:
            await flush_scope_safely(
                session, scope, duration_ms=int((time.monotonic() - started) * 1000)
            )
        end_request_scope(scope_token)


async def mark_file_failed(file_id: str, message: str) -> None:
    try:
        async with SessionLocal() as session:
            row = await session.get(KbFile, file_id)
            if row is None or row.status not in IN_FLIGHT_STATUSES:
                return
            row.status = STATUS_FAILED
            row.error_message = message[:500]
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - best effort bookkeeping
        logger.warning("[kb_job] mark failed record error: {}", str(exc)[:200])


def _active_job_ids(prefix: str) -> set[str]:
    return {
        task.get_name().split(":", 1)[1]
        for task in list(_tasks)
        if not task.done() and task.get_name().startswith(prefix)
    }


async def recover_interrupted_jobs() -> int:
    """把上一次进程遗留的在途状态收口，避免文件永远停在转圈。"""
    active_files = _active_job_ids("kb-file:")
    active_bases = _active_job_ids("kb-reindex:")
    async with SessionLocal() as session:
        file_rows = (
            await session.execute(select(KbFile).where(KbFile.status.in_(IN_FLIGHT_STATUSES)))
        ).scalars().all()
        files = [row for row in file_rows if row.id not in active_files]
        for row in files:
            row.status = STATUS_FAILED
            row.error_message = _RESTART_MESSAGE
        base_rows = (
            await session.execute(
                select(KnowledgeBase).where(KnowledgeBase.reindex_status == REINDEX_PROCESSING)
            )
        ).scalars().all()
        bases = [kb for kb in base_rows if kb.id not in active_bases]
        for kb in bases:
            kb.reindex_status = REINDEX_FAILED
            kb.reindex_error = "服务重启导致重建中断，可重新发起重建"
        await session.commit()
    return len(files) + len(bases)


def pending_jobs() -> int:
    return len(_tasks)
