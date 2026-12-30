"""Append-only persistence for step-level pipeline state snapshots."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from loguru import logger
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from app.core.database import SessionLocal
from app.models.base import utcnow
from app.models.session import PipelineCheckpoint

CHECKPOINT_RETENTION_DAYS = 7


async def append_checkpoint(run_id: int, kind: str, state: dict[str, Any]) -> None:
    """Append one snapshot in its own short transaction; failures never break the run."""
    if not run_id:
        return
    try:
        async with SessionLocal() as session:
            max_seq = (
                await session.execute(
                    select(func.max(PipelineCheckpoint.seq)).where(
                        PipelineCheckpoint.run_id == run_id
                    )
                )
            ).scalar()
            session.add(
                PipelineCheckpoint(
                    run_id=run_id,
                    seq=int(max_seq or 0) + 1,
                    kind=kind,
                    state_json=state,
                    created_at=utcnow(),
                )
            )
            await session.commit()
    except IntegrityError:
        logger.warning("[checkpoint] duplicate seq dropped run={} kind={}", run_id, kind)
    except Exception as exc:  # noqa: BLE001 - snapshots are best-effort observability
        logger.warning(
            "[checkpoint] persist failed run={} kind={} err={}",
            run_id,
            kind,
            str(exc)[:200],
        )


async def list_checkpoints(session: Any, run_id: int) -> list[PipelineCheckpoint]:
    rows = (
        await session.execute(
            select(PipelineCheckpoint)
            .where(PipelineCheckpoint.run_id == run_id)
            .order_by(PipelineCheckpoint.seq)
        )
    ).scalars().all()
    return list(rows)


async def latest_checkpoint(session: Any, run_id: int) -> PipelineCheckpoint | None:
    return (
        await session.execute(
            select(PipelineCheckpoint)
            .where(PipelineCheckpoint.run_id == run_id)
            .order_by(PipelineCheckpoint.seq.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def purge_old_checkpoints(days: int = CHECKPOINT_RETENTION_DAYS) -> int:
    cutoff = utcnow() - timedelta(days=days)
    async with SessionLocal() as session:
        result = await session.execute(
            delete(PipelineCheckpoint).where(PipelineCheckpoint.created_at < cutoff)
        )
        await session.commit()
        return int(result.rowcount or 0)
