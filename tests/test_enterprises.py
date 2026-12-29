from __future__ import annotations

import pytest
from sqlalchemy import select

from app.core.errors import ServiceError
from app.models.agent import Agent, AgentScenario
from app.models.end_user import EndUser, EndUserEnterprise, Enterprise
from app.models.session import ChatSession
from app.services.chat import ChatService
from app.services.counterpart_config import (
    normalize_counterpart_config,
)
from app.services.enterprises import (
    create_enterprise,
    ensure_binding,
    resolve_current_enterprise,
)


class FakeModel:
    def __init__(self, text: str = "你好") -> None:
        self.text = text

    async def ainvoke(self, _messages, **_kwargs):
        from langchain_core.messages import AIMessage

        return AIMessage(content=self.text)

    async def astream(self, _messages, **_kwargs):
        from langchain_core.messages import AIMessageChunk

        yield AIMessageChunk(content=self.text)


class FakeChatModel(FakeModel):
    def bind(self, **_kwargs):
        return self

    def with_structured_output(self, *_args, **_kwargs):
        return self


def _service(session) -> ChatService:
    return ChatService(session, model_factory=lambda **_kwargs: FakeChatModel())


async def _seed_org(session, *, name: str = "测试公司", api_key_id=None):
    enterprise = Enterprise(api_key_id=api_key_id, name=name)
    session.add(enterprise)
    await session.commit()
    await session.refresh(enterprise)
    return enterprise


async def _seed_user(session, user_id: str) -> EndUser:
    user = EndUser(id=user_id, basic_info={"name": "张三"}, profile="")
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


async def _seed_agent(session, extra: dict, name: str = "企业助手"):
    agent = Agent(name=name, system_prompt="你是测试助手")
    session.add(agent)
    await session.flush()
    scenario = AgentScenario(
        agent_id=agent.id,
        name=f"{name}-场景",
        system_prompt="场景提示",
        extra=extra,
    )
    session.add(scenario)
    await session.commit()
    await session.refresh(agent)
    await session.refresh(scenario)
    # Bind the pipeline plugins required by ChatService._ensure_pipeline_plugins.
    from app.services.tool_bindings import ScenarioToolService

    service = ScenarioToolService(session)
    await service.ensure_defaults(scenario.id)
    await session.commit()
    return agent, scenario


def test_counterpart_config_normalization() -> None:
    default = normalize_counterpart_config({}, strict=True)
    assert default == {
        "type": "person",
        "organization_source": "person",
        "default_enterprise_id": "",
    }
    org = normalize_counterpart_config(
        {
            "counterpart": {
                "type": "organization",
                "organization_source": "init_api",
            }
        },
        strict=True,
    )
    assert org["type"] == "organization"
    assert org["organization_source"] == "init_api"
    default_source = normalize_counterpart_config(
        {"counterpart": {"type": "organization"}}, strict=True
    )
    assert default_source["organization_source"] == "init_api"
    with pytest.raises(ServiceError):
        normalize_counterpart_config(
            {"counterpart": {"type": "organization", "organization_source": "scenario_default"}},
            strict=True,
        )
    with pytest.raises(ServiceError):
        normalize_counterpart_config(
            {"counterpart": {"type": "alien"}}, strict=True
        )
    loose = normalize_counterpart_config({"counterpart": {"type": "bogus"}}, strict=False)
    assert loose["type"] == "person"


async def test_create_enterprise_idempotent(session) -> None:
    ent, created = await create_enterprise(
        session, {"name": "乙公司", "external_ref": "ent-1"}
    )
    assert created is True
    again, created2 = await create_enterprise(
        session, {"name": "乙公司", "external_ref": "ent-1", "industry": "互联网"}
    )
    assert created2 is False
    assert again.id == ent.id
    assert again.industry == "互联网"


async def test_person_scenario_ignores_enterprise(session) -> None:
    enterprise = await _seed_org(session, name="戊公司")
    user = await _seed_user(session, "u_person")
    await ensure_binding(session, user, enterprise)
    scenario = AgentScenario(agent_id="agent-y", name="p", extra={})
    found, binding = await resolve_current_enterprise(
        session,
        scenario=scenario,
        end_user=user,
        request_enterprise_id=enterprise.id,
    )
    assert found is None and binding is None


async def test_chat_flow_auto_binds_scenario_default_enterprise(session) -> None:
    enterprise = await _seed_org(session, name="壬公司")
    agent, scenario = await _seed_agent(
        session,
        extra={
            "counterpart": {
                "type": "organization",
                "organization_source": "scenario_default",
                "default_enterprise_id": enterprise.id,
            }
        },
        name="org-flow",
    )
    result = await _service(session).run(
        agent_id=agent.id, scenario_id=scenario.id, message="你好"
    )
    chat_session = await session.get(ChatSession, result.session_id)
    assert chat_session.enterprise_id == enterprise.id
    assert result.enterprise_id == enterprise.id
    binding = (
        await session.execute(
            select(EndUserEnterprise).where(
                EndUserEnterprise.user_id == result.user_id,
                EndUserEnterprise.enterprise_id == enterprise.id,
            )
        )
    ).scalar_one_or_none()
    assert binding is not None and binding.source == "scenario_default"


