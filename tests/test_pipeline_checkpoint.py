from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.database import SessionLocal
from app.models.base import utcnow
from app.models.session import PipelineCheckpoint
from app.services.pipeline_checkpoints import (
    append_checkpoint,
    latest_checkpoint,
    list_checkpoints,
    purge_old_checkpoints,
)


@pytest.mark.asyncio
async def test_append_checkpoint_increments_seq() -> None:
    await append_checkpoint(11, "step_merged", {"v": 1, "n": 1})
    await append_checkpoint(11, "terminal", {"v": 1, "n": 2})

    async with SessionLocal() as session:
        rows = await list_checkpoints(session, 11)

    assert [row.seq for row in rows] == [1, 2]
    assert [row.kind for row in rows] == ["step_merged", "terminal"]
    assert rows[0].state_json == {"v": 1, "n": 1}


@pytest.mark.asyncio
async def test_latest_checkpoint_returns_highest_seq() -> None:
    await append_checkpoint(12, "step_merged", {"step": 1})
    await append_checkpoint(12, "replanned", {"step": 2})

    async with SessionLocal() as session:
        latest = await latest_checkpoint(session, 12)

    assert latest is not None
    assert latest.seq == 2
    assert latest.kind == "replanned"


@pytest.mark.asyncio
async def test_seq_unique_per_run() -> None:
    async with SessionLocal() as session:
        session.add(
            PipelineCheckpoint(
                run_id=13, seq=1, kind="step_merged", state_json={"v": 1}
            )
        )
        await session.commit()
        session.add(
            PipelineCheckpoint(
                run_id=13, seq=1, kind="terminal", state_json={"v": 1}
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()


@pytest.mark.asyncio
async def test_purge_old_checkpoints_only_removes_expired() -> None:
    async with SessionLocal() as session:
        session.add_all(
            [
                PipelineCheckpoint(
                    run_id=14,
                    seq=1,
                    kind="step_merged",
                    state_json={"v": 1},
                    created_at=utcnow() - timedelta(days=9),
                ),
                PipelineCheckpoint(
                    run_id=14,
                    seq=2,
                    kind="terminal",
                    state_json={"v": 1},
                    created_at=utcnow(),
                ),
            ]
        )
        await session.commit()

    removed = await purge_old_checkpoints(days=7)

    async with SessionLocal() as session:
        rows = await list_checkpoints(session, 14)

    assert removed == 1
    assert [row.seq for row in rows] == [2]
