import asyncio

import pytest

from app.core.database import SessionLocal
from app.models.session import PipelineRun
from app.services import chat_runs
from app.services.chat import PreparedRun


def _prepared(run_pk: int, public_id: str) -> PreparedRun:
    return PreparedRun(
        run_pk=run_pk,
        run_public_id=public_id,
        session_id="s1",
        agent_id="a1",
        scenario_id="",
        user_id="u1",
        user_created=False,
        user_message_id=1,
        message="hi",
        external_user_id="u1",
        api_key_id="k1",
        request_id="r1",
        trace_id="t1",
    )


async def _make_run(public_id: str, status: str = "running") -> int:
    async with SessionLocal() as session:
        run = PipelineRun(public_id=public_id, session_id="s1", status=status)
        session.add(run)
        await session.commit()
        return run.id


@pytest.mark.asyncio
async def test_subscribe_catches_up_beyond_ring_without_error():
    run_pk = await _make_run("run-backlog")
    broker = chat_runs.RunBroker(_prepared(run_pk, "run-backlog"))
    chat_runs._runs["run-backlog"] = broker
    for i in range(2500):
        broker.publish("delta", {"i": i})
    broker.publish("done", {"run_id": "run-backlog"}, notify=False)
    broker.finished.set()

    seen = [seq async for seq, _e, _d in chat_runs.subscribe("run-backlog", 0)]
    assert seen == list(range(1, 2502))


@pytest.mark.asyncio
async def test_subscribe_live_follow_and_terminal():
    run_pk = await _make_run("run-live")
    broker = chat_runs.RunBroker(_prepared(run_pk, "run-live"))
    chat_runs._runs["run-live"] = broker

    async def consumer():
        return [(seq, ev) async for seq, ev, _d in chat_runs.subscribe("run-live", 0)]

    task = asyncio.create_task(consumer())
    await asyncio.sleep(0.05)
    for i in range(10):
        broker.publish("delta", {"i": i})
    await asyncio.sleep(0.05)
    broker.publish("done", {"status": "done"}, notify=False)
    broker.finished.set()
    broker._notify()
    result = await asyncio.wait_for(task, timeout=3)
    assert [seq for seq, _ in result] == list(range(1, 12))
    assert result[-1][1] == "done"
