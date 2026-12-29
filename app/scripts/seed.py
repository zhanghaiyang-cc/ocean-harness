from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.mcp.admin_ops import ALL_OPS_TOOL_IDS
from app.mcp.tools.scheduled_tasks import SCHEDULED_TASK_TOOLS
from app.models.agent import Agent, AgentScenario
from app.services.agents import AgentService
from app.services.scenarios import ScenarioService
from app.services.tool_bindings import ScenarioToolService

BUILTIN_AGENT = "Ocean 通用助手"
BUILTIN_SCENARIO = "运营助手"
# The ops assistant is where server inspection naturally lives, so it owns the
# built-in scheduled-task tools; other scenarios opt in through the admin console.
BUILTIN_SCENARIO_TOOL_IDS: tuple[str, ...] = (*ALL_OPS_TOOL_IDS, *(t.id for t in SCHEDULED_TASK_TOOLS))

AGENT_DESCRIPTION = "Ocean Harness 通用助手"
AGENT_PROMPT = (
    "你是 OceanHarness 的通用助手，面向使用 OceanHarness 平台的用户提供支持。\n\n"
    "你的职责是围绕平台相关的通用问题提供准确、有用的协助，重点关注信息查询与问题解答，"
    "帮助用户理解和使用平台能力。\n\n"
    "表达上保持简洁、友好、条理清晰；遇到不确定或信息不足的情况，如实说明并避免编造，"
    "必要时向用户澄清需求。"
)

SCENARIO_DESCRIPTION = "Ocean Harness运营助手"
SCENARIO_PROMPT = (
    "当前场景是 Ocean Harness 系统的日常运营操作，需要合理使用现有工具完成用户安排的运营任务，"
    "保障运营工作顺利推进。\n\n"
    "约束:\n"
    "- 仅执行与 Ocean Harness 系统运营相关的任务，不处理与该场景无关的请求。\n"
    "- 如用户需求超出工具调用权限或能力范围，应向用户说明情况并拒绝。\n"
    "- 不编造不存在的工具、权限或能力，不擅自扩大任务边界。\n\n"
    "数据查询纪律：\n"
    "- 统计数量、增长或趋势时，优先使用聚合统计工具（如 ops_entity_count），"
    "不要通过翻页列举明细来计数。\n"
    "- 明细查询只取回答所需的少量记录（一般不超过 20 条），不要为了完整性反复翻页。\n"
    "- 工具结果提示已截断或数据量过大时，先收窄筛选条件（时间、Agent、场景、关键词）"
    "或改用统计工具，不要重复拉取全量数据。"
)


async def seed_builtin(session: AsyncSession) -> dict[str, str]:
    """Seed the built-in ops assistant. Idempotent per agent and scenario."""
    agent = (
        await session.execute(select(Agent).where(Agent.name == BUILTIN_AGENT))
    ).scalar_one_or_none()
    agent_created = agent is None
    if agent is None:
        agent = await AgentService(session).create(
            {
                "name": BUILTIN_AGENT,
                "description": AGENT_DESCRIPTION,
                "system_prompt": AGENT_PROMPT,
                "temperature": 0.2,
                "is_active": True,
            }
        )

    scenario = (
        await session.execute(
            select(AgentScenario).where(
                AgentScenario.agent_id == agent.id,
                AgentScenario.name == BUILTIN_SCENARIO,
            )
        )
    ).scalar_one_or_none()
    if scenario is not None:
        await session.commit()
        return {
            "agent_id": agent.id,
            "scenario_id": scenario.id,
            "status": "updated" if agent_created else "exists",
        }

    scenario = await ScenarioService(session).create(
        {
            "agent_id": agent.id,
            "name": BUILTIN_SCENARIO,
            "description": SCENARIO_DESCRIPTION,
            "system_prompt": SCENARIO_PROMPT,
            "welcome_message": "",
            "is_active": True,
        }
    )

    tool_service = ScenarioToolService(session)
    await tool_service.ensure_defaults(scenario.id)
    for tool_id in BUILTIN_SCENARIO_TOOL_IDS:
        await tool_service.bind(scenario.id, tool_id, sort=0)

    await session.commit()
    return {"agent_id": agent.id, "scenario_id": scenario.id, "status": "created"}