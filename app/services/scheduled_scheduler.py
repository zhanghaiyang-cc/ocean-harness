from __future__ import annotations

import asyncio
from datetime import datetime

from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.agent import Agent, AgentScenario
from app.models.base import utcnow
from app.models.scheduled_task import ScheduledTask, ScheduledTaskEvent, ScheduledTaskResult
from app.services import runtime, schedule_rules
from app.services.scheduled_events import publish
from app.services.scheduled_executor import execute_result, send_result_email


def result_from_task(
    task: ScheduledTask,
    scheduled_for: datetime,
    *,
    status: str,
    now: datetime,
    agent_name: str = "",
    scenario_name: str = "",
) -> ScheduledTaskResult:
    return ScheduledTaskResult(
        task_id=task.id,
        end_user_id=task.end_user_id,
        scheduled_for=scheduled_for,
        task_name=task.name,
        task_type=task.task_type,
        instruction=task.instruction,
        inspection_checks_json=list(task.inspection_checks_json or []),
        agent_id=task.agent_id,
        agent_name=agent_name,
        scenario_id=task.scenario_id,
        scenario_name=scenario_name,
        status=status,
        started_at=now if status == "running" else None,
        finished_at=now if status == "skipped" else None,
        result_text="服务停机期间错过的计划" if status == "skipped" else "",
        email_status="pending" if task.email_enabled and status == "running" else "disabled",
    )


async def _event(session: AsyncSession, result: ScheduledTaskResult, event_type: str) -> ScheduledTaskEvent:
    event = ScheduledTaskEvent(
        end_user_id=result.end_user_id,
        task_id=result.task_id,
        result_id=result.id,
        event_type=event_type,
    )
    session.add(event)
    await session.flush()
    return event


async def recover_interrupted(*, now: datetime | None = None) -> int:
    """Fail only the previous process's running rows; their schedule is never replayed."""
    current = now or utcnow()
    published: list[ScheduledTaskEvent] = []
    active_ids = scheduler.active_result_ids()
    async with SessionLocal() as session:
        rows = (
            (await session.execute(select(ScheduledTaskResult).where(ScheduledTaskResult.status == "running")))
            .scalars()
            .all()
        )
        rows = [row for row in rows if row.id not in active_ids]
        for result in rows:
            result.status = "failed"
            result.error = "服务重启导致执行中断"
            result.finished_at = current
            task = await session.get(ScheduledTask, result.task_id)
            if task is not None:
                task.last_run_at = current
                if task.repeat_type == "once" and task.status == "enabled":
                    task.status = "expired"
                    task.next_run_at = None
            published.append(await _event(session, result, "result_completed"))
        await session.commit()
    for event in published:
        publish(event)
    for event in published:
        async with SessionLocal() as session:
            result = await session.get(ScheduledTaskResult, event.result_id)
            task = await session.get(ScheduledTask, event.task_id)
            if result is None or task is None or not task.email_enabled:
                continue
            try:
                await send_result_email(session, result, task)
                await session.commit()
            except Exception as exc:  # noqa: BLE001 - recovery email cannot block scheduling
                await session.rollback()
                logger.warning("scheduled recovery email failed result={} error={}", result.id, exc)
    return len(rows)


async def _claim_one(task_id: str, now: datetime) -> str | None:
    async with SessionLocal() as session:
        task = (
            await session.execute(select(ScheduledTask).where(ScheduledTask.id == task_id).with_for_update())
        ).scalar_one_or_none()
        if task is None or task.status != "enabled" or task.next_run_at is None or task.next_run_at > now:
            return None
        if task.valid_until is not None and now >= task.valid_until:
            task.status = "expired"
            task.next_run_at = None
            await session.commit()
            return None
        scheduled: list[datetime] = []
        cursor = task.next_run_at
        while cursor is not None and cursor <= now:
            if task.valid_until is not None and cursor >= task.valid_until:
                break
            scheduled.append(cursor)
            if task.repeat_type == "once":
                break
            cursor = schedule_rules.next_run_at(
                task.repeat_type, task.repeat_params_json, task.timezone, cursor, valid_until=task.valid_until
            )
        if not scheduled:
            task.status = "expired"
            task.next_run_at = None
            await session.commit()
            return None
        agent = await session.get(Agent, task.agent_id)
        scenario = await session.get(AgentScenario, task.scenario_id)
        for planned in scheduled[:-1]:
            existing = (
                await session.execute(
                    select(ScheduledTaskResult.id).where(
                        ScheduledTaskResult.task_id == task.id,
                        ScheduledTaskResult.scheduled_for == planned,
                    )
                )
            ).scalar_one_or_none()
            if existing is None:
                session.add(
                    result_from_task(
                        task,
                        planned,
                        status="skipped",
                        now=now,
                        agent_name=agent.name if agent else "",
                        scenario_name=scenario.name if scenario else "",
                    )
                )
        latest = scheduled[-1]
        existing_running = (
            await session.execute(
                select(ScheduledTaskResult).where(
                    ScheduledTaskResult.task_id == task.id,
                    ScheduledTaskResult.scheduled_for == latest,
                )
            )
        ).scalar_one_or_none()
        if existing_running is not None:
            return None
        result = result_from_task(
            task,
            latest,
            status="running",
            now=now,
            agent_name=agent.name if agent else "",
            scenario_name=scenario.name if scenario else "",
        )
        session.add(result)
        next_at = (
            None
            if task.repeat_type == "once"
            else schedule_rules.next_run_at(
                task.repeat_type, task.repeat_params_json, task.timezone, latest, valid_until=task.valid_until
            )
        )
        task.next_run_at = next_at
        if task.repeat_type != "once" and next_at is None:
            task.status = "expired"
        try:
            await session.flush()
            await session.commit()
            return result.id
        except IntegrityError:
            # Another worker inserted the same (task_id, scheduled_for) first.
            await session.rollback()
            return None


async def claim_due_tasks(*, now: datetime | None = None, limit: int = 100) -> list[str]:
    current = now or utcnow()
    async with SessionLocal() as session:
        ids = list(
            (
                await session.execute(
                    select(ScheduledTask.id)
                    .where(ScheduledTask.status == "enabled", ScheduledTask.next_run_at <= current)
                    .order_by(ScheduledTask.next_run_at, ScheduledTask.id)
                    .limit(limit)
                )
            ).scalars()
        )
    claimed: list[str] = []
    for task_id in ids:
        result_id = await _claim_one(task_id, current)
        if result_id:
            claimed.append(result_id)
    return claimed


class ScheduledTaskScheduler:
    def __init__(self) -> None:
        self._loop: asyncio.Task[None] | None = None
        self._running: set[asyncio.Task[None]] = set()
        self._stopping = False

    async def run_once(self, *, now: datetime | None = None) -> list[str]:
        ids = await claim_due_tasks(now=now)
        for result_id in ids:
            if len(self._running) >= settings.scheduled_task_max_concurrency:
                await asyncio.gather(*tuple(self._running), return_exceptions=True)
            task = asyncio.create_task(
                self._execute_isolated(result_id),
                name=f"scheduled-result:{result_id}",
            )
            self._running.add(task)
            task.add_done_callback(self._running.discard)
        return ids

    def active_result_ids(self) -> set[str]:
        return {
            task.get_name().split(":", 1)[1]
            for task in list(self._running)
            if not task.done() and task.get_name().startswith("scheduled-result:")
        }

    @staticmethod
    async def _execute_isolated(result_id: str) -> None:
        try:
            await execute_result(result_id)
        except Exception as exc:  # noqa: BLE001 - one result cannot stop the scheduler
            logger.exception("scheduled execution escaped isolation result={} error={}", result_id, exc)

    async def _poll(self) -> None:
        while not self._stopping and not runtime.is_draining():
            try:
                await self.run_once()
            except Exception as exc:  # noqa: BLE001 - database recovery happens next tick
                logger.warning("scheduled scheduler poll failed: {}", exc)
            await asyncio.sleep(max(0.2, settings.scheduled_task_poll_seconds))

    def start(self) -> None:
        if self._loop is None or self._loop.done():
            self._stopping = False
            self._loop = asyncio.create_task(self._poll(), name="scheduled-task-scheduler")

    async def stop(self) -> None:
        self._stopping = True
        if self._loop is not None:
            self._loop.cancel()
            await asyncio.gather(self._loop, return_exceptions=True)
            self._loop = None
        if self._running:
            await asyncio.gather(*tuple(self._running), return_exceptions=True)
        self._running.clear()


scheduler = ScheduledTaskScheduler()


def active_count() -> int:
    return sum(1 for task in list(scheduler._running) if not task.done())


async def start_scheduler() -> None:
    await recover_interrupted()
    scheduler.start()


async def stop_scheduler() -> None:
    await scheduler.stop()
