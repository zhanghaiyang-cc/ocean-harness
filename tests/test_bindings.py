import pytest

from app.core.errors import ServiceError
from app.services.agents import AgentService
from app.services.scenarios import ScenarioService
from app.services.skills import SkillService
from app.services.tool_bindings import ScenarioToolService


async def _scenario(session):
    agent = await AgentService(session).create({"name": f"agent-{id(session)}"})
    return await ScenarioService(session).create(
        {"agent_id": agent.id, "name": "默认场景"}
    )


async def test_install_defaults_creates_two_slots(session) -> None:
    scenario = await _scenario(session)
    service = ScenarioToolService(session)
    result = await service.ensure_defaults(scenario.id)
    assert len(result["created"]) == 2
    rows = await service.list_rows(scenario.id)
    assert {row.slot for row in rows} == {"gatekeeper", "reply_finalizer"}
    assert {row.tool_id for row in rows} == {
        "pipeline_default_gatekeeper",
        "pipeline_default_reply_finalizer_sse",
    }


async def test_retired_plugin_binding_is_rejected(session) -> None:
    scenario = await _scenario(session)
    service = ScenarioToolService(session)
    with pytest.raises(ServiceError) as excinfo:
        await service.bind(scenario.id, "pipeline_default_planner")
    assert excinfo.value.status_code == 404


async def test_binding_plugin_replaces_same_slot(session) -> None:
    scenario = await _scenario(session)
    service = ScenarioToolService(session)
    await service.ensure_defaults(scenario.id)
    await service.bind(scenario.id, "pipeline_default_gatekeeper")
    rows = await service.list_rows(scenario.id)
    gatekeepers = [row for row in rows if row.slot == "gatekeeper"]
    assert len(gatekeepers) == 1
    assert gatekeepers[0].tool_id == "pipeline_default_gatekeeper"


async def test_business_tool_cannot_carry_slot(session) -> None:
    scenario = await _scenario(session)
    service = ScenarioToolService(session)
    with pytest.raises(ServiceError):
        await service.bind(scenario.id, "web_fetch", slot="gatekeeper")


async def test_slot_binding_cannot_be_unbound(session) -> None:
    scenario = await _scenario(session)
    service = ScenarioToolService(session)
    await service.ensure_defaults(scenario.id)
    gatekeeper = next(row for row in await service.list_rows(scenario.id) if row.slot == "gatekeeper")
    with pytest.raises(ServiceError) as excinfo:
        await service.unbind(scenario.id, gatekeeper.id)
    assert excinfo.value.status_code == 409
    assert len(await service.list_rows(scenario.id)) == 2


async def test_business_tool_binding_can_be_unbound(session) -> None:
    scenario = await _scenario(session)
    service = ScenarioToolService(session)
    row = await service.bind(scenario.id, "web_fetch")
    await service.unbind(scenario.id, row.id)
    assert await service.list_rows(scenario.id) == []


async def test_skill_binding_builds_prompt(session) -> None:
    """Scenario skill binding was retired; skills are now read-only library entries."""
    skill = await SkillService(session).create({"name": "style", "content": "answer briefly"})
    assert skill.name == "style"
    assert not hasattr(SkillService(session), "bind")
