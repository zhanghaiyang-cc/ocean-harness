from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.errors import ServiceError
from app.models.base import utcnow
from app.models.scheduled_task import (
    ScheduledTask,
    ScheduledTaskDraft,
    ScheduledTaskResult,
)
from app.services import schedule_rules
from app.services.schedule_rules import ScheduleRuleError
from app.services.scheduled_scheduler import claim_due_tasks
from app.services.scheduled_tasks import confirm_draft, create_draft

OPERATIONS = [
    "openListScheduledTasks",
    "openGetScheduledTask",
    "openPatchScheduledTask",
    "openListScheduledTaskResults",
    "openGetScheduledTaskResult",
    "openReadScheduledTaskResults",
    "openReadScheduledTaskResult",
    "openStreamScheduledTaskEvents",
]


def task_row(user_id: str, key_id: str, agent_id: str, scenario_id: str, **overrides) -> ScheduledTask:
    now = overrides.pop("now", datetime(2026, 12, 2, 0, 0))
    values = {
        "end_user_id": user_id,
        "api_key_id": key_id,
        "creator_end_user_id": user_id,
        "agent_id": agent_id,
        "scenario_id": scenario_id,
        "name": "服务器巡检",
        "task_type": "inspection",
        "instruction": "检查内存",
        "inspection_checks_json": [{"type": "memory"}],
        "repeat_type": "daily",
        "repeat_params_json": {"time": "10:00:00"},
        "timezone": "Asia/Shanghai",
        "status": "enabled",
        "next_run_at": schedule_rules.first_run_at("daily", {"time": "10:00"}, "Asia/Shanghai", now),
    }
    values.update(overrides)
    return ScheduledTask(**values)


def test_six_schedule_rules_and_calendar_gaps() -> None:
    created = datetime(2026, 12, 2, 0, 0)
    assert schedule_rules.first_run_at("interval", {"minutes": 30}, "Asia/Shanghai", created) == datetime(
        2026, 12, 2, 0, 30
    )
    assert schedule_rules.first_run_at("once", {"at": "2026-12-05 10:00"}, "Asia/Shanghai", created) == datetime(
        2026, 12, 5, 2
    )
    assert schedule_rules.first_run_at("daily", {"time": "10:00"}, "Asia/Shanghai", created) == datetime(2026, 12, 2, 2)
    assert schedule_rules.first_run_at("weekly", {"weekday": 1, "time": "10:00"}, "Asia/Shanghai", created) == datetime(
        2026, 12, 7, 2
    )
    assert schedule_rules.first_run_at(
        "monthly", {"day": 31, "time": "10:00"}, "Asia/Shanghai", datetime(2026, 2, 1)
    ) == datetime(2026, 3, 31, 2)
    assert schedule_rules.first_run_at(
        "yearly", {"month": 2, "day": 29, "time": "10:00"}, "Asia/Shanghai", datetime(2027, 1, 1)
    ) == datetime(2028, 2, 29, 2)
    assert (
        schedule_rules.first_run_at("daily", {"time": "10:00"}, "Asia/Shanghai", created, valid_until=created) is None
    )
    with pytest.raises(ScheduleRuleError):
        schedule_rules.first_run_at("daily", {}, "Asia/Shanghai", created)
    with pytest.raises(ScheduleRuleError):
        schedule_rules.first_run_at("interval", {"minutes": 0}, "Asia/Shanghai", created)


async def test_draft_requires_later_explicit_confirmation_and_is_idempotent(session) -> None:
    now = utcnow()
    draft = await create_draft(
        session,
        end_user_id="u1",
        api_key_id="k1",
        agent_id="a1",
        scenario_id="s1",
        source_session_id="chat1",
        created_message_id=10,
        args={
            "name": "每30分钟内存",
            "task_type": "inspection",
            "instruction": "检查内存",
            "inspection_checks": ["内存"],
            "repeat_type": "interval",
            "repeat_params": {"minutes": 30},
        },
        now=now,
    )
    await session.commit()
    assert draft["status"] == "awaiting_confirmation"
    assert len(draft["nextRuns"]) == 3
    with pytest.raises(ServiceError):
        await confirm_draft(
            session,
            draft_id=draft["draftId"],
            supplied_hash=draft["payloadHash"],
            end_user_id="u1",
            api_key_id="k1",
            agent_id="a1",
            scenario_id="s1",
            source_session_id="chat1",
            current_message_id=11,
            current_user_message="看起来不错",
            now=now,
        )
    task = await confirm_draft(
        session,
        draft_id=draft["draftId"],
        supplied_hash=draft["payloadHash"],
        end_user_id="u1",
        api_key_id="k1",
        agent_id="a1",
        scenario_id="s1",
        source_session_id="chat1",
        current_message_id=11,
        current_user_message="确认创建",
        now=now,
    )
    await session.commit()
    again = await confirm_draft(
        session,
        draft_id=draft["draftId"],
        supplied_hash=draft["payloadHash"],
        end_user_id="u1",
        api_key_id="k1",
        agent_id="a1",
        scenario_id="s1",
        source_session_id="chat1",
        current_message_id=12,
        current_user_message="确认创建",
        now=now,
    )
    assert again.id == task.id
    assert task.next_run_at == now + timedelta(minutes=30)
    assert (
        await session.scalar(select(ScheduledTaskDraft).where(ScheduledTaskDraft.id == draft["draftId"]))
    ).status == "consumed"


async def test_claim_is_idempotent_and_only_latest_missed_runs(session) -> None:
    now = datetime(2026, 12, 2, 2, 0)
    task = task_row(
        "u1",
        "k1",
        "a1",
        "s1",
        repeat_type="interval",
        repeat_params_json={"interval_minutes": 30},
        next_run_at=now - timedelta(hours=2),
    )
    session.add(task)
    await session.commit()
    first = await claim_due_tasks(now=now)
    second = await claim_due_tasks(now=now)
    assert len(first) == 1 and second == []
    results = (await session.scalars(select(ScheduledTaskResult).where(ScheduledTaskResult.task_id == task.id))).all()
    assert sorted(item.status for item in results) == ["running", "skipped", "skipped", "skipped", "skipped"]
    await session.refresh(task)
    assert task.next_run_at == now + timedelta(minutes=30)


async def test_scheduled_tools_require_scenario_binding(session) -> None:
    from app.models.agent import Agent, AgentScenario
    from app.pipeline.context import PipelineContext
    from app.pipeline.tool_catalog import ToolCatalog
    from app.services.tool_bindings import ScenarioToolService

    session.add(Agent(id="agent-bind", name="agent-bind"))
    session.add(AgentScenario(id="sc-bind", agent_id="agent-bind", name="绑定测试"))
    await session.flush()
    service = ScenarioToolService(session)

    unbound = await ToolCatalog(service).load(
        PipelineContext(scenario_id="sc-bind", session_id="s", user_message="x", agent_id="agent-bind")
    )
    unbound_names = {spec["name"] for spec in unbound}
    assert "scheduled_task_preview" not in unbound_names
    assert "scheduled_task_create" not in unbound_names

    await service.bind("sc-bind", "scheduled_task_preview", sort=0)
    await service.bind("sc-bind", "scheduled_task_create", sort=0)
    bound = await ToolCatalog(service).load(
        PipelineContext(scenario_id="sc-bind", session_id="s", user_message="x", agent_id="agent-bind")
    )
    bound_names = {spec["name"] for spec in bound}
    assert {"scheduled_task_preview", "scheduled_task_create"} <= bound_names


# ------------------------------------------------------------------ preview honesty / schema / prompts


