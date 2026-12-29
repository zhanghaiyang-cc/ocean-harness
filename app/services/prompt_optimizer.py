"""Generate agent identity prompts and scenario task prompts with the system default model."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger

from app.core import llm_registry
from app.core.errors import ServiceError
from app.core.llm import get_chat_model

AGENT_SYSTEM_PROMPT = """你是提示词工程师。请根据用户提供的信息，生成一段 Agent 系统提示词。

这段提示词只负责给 Agent 分配身份，例如：你是 OceanHarness 的通用助手。

要求：
1. 只写身份设定，不要写具体业务任务、操作流程或工具使用方法。
2. 用 2-3 个自然段组织内容，段落之间空一行：
   第一段说明"你是谁、服务什么对象或领域"；
   第二段说明职责范围与工作重点；
   第三段说明表达风格，以及遇到不确定信息时的处理原则。
3. 每段控制在 1-2 句话，避免输出一整段长文。
4. 如果已有提示词，保留其中仍然正确的内容并加以完善，不要简单照抄描述。
5. 输出中文纯文本，不要使用 Markdown 标题、代码块、引号包裹或解释说明。
"""

SCENARIO_SYSTEM_PROMPT = """你是提示词工程师。请根据用户提供的信息，生成一段场景提示词。

这段提示词负责描述当前场景的工作内容与任务边界，例如：
当前场景是 Ocean Harness 系统的运营操作，需要合理使用工具完成用户安排的运营任务。

约束:
- 如果用户提出的需求超出工具调用权限或能力，就向用户说明并拒绝。

要求：
1. 第一段用 1-2 句话说明当前场景的工作内容与目标。
2. 另起一段写"约束:"，每条约束单独一行并以"- "开头，给出 1-3 条任务边界。
3. 如果场景会查询数据或调用列表类工具，约束中必须包含数据边界：
   统计数量/趋势先用聚合统计工具，明细只取少量记录，禁止翻页穷举全量数据，
   结果被截断时先收窄筛选条件。
4. 聚焦场景职责、任务范围与约束，不要重复 Agent 的身份设定。
5. 根据已有提示词完善，不要照抄场景名称或描述，也不要编造不存在的工具、权限或能力。
6. 输出中文纯文本，不要使用 Markdown 标题或代码块，不要输出解释说明。
"""

AGENT_TOOL_DESCRIPTION = """你是 MCP 工具说明书撰写者。请根据一个「智能体场景」的信息，写一段供其他大模型判断"是否该调用该工具"的中文说明。

要求：
1. 只输出一段纯文本（1-3 句，≤200 字），不要 Markdown、不要标题、不要代码块、不要引号包裹。
2. 必须说清四件事：这个工具能做什么（能力范围）、它的输入是什么（一句话即可）、什么情况下应该调用它、调用后大致得到什么输出。
3. 只能依据给定信息描述；不得编造未列出的工具、技能、数据源或能力。
4. 不要写内部实现、接口路径、模型名或代码细节。
5. 不要以"该工具"以外的自称开头，不要重复场景名称作为标题。
"""


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(content or "")


def _clean(text: str) -> str:
    value = text.strip()
    if value.startswith("```"):
        lines = value.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        value = "\n".join(lines).strip()
    return value


async def _generate(system_prompt: str, user_prompt: str) -> str:
    try:
        model = get_chat_model(
            call_point=llm_registry.CALL_POINT_DEFAULT,
            temperature=0.3,
            max_tokens=1200,
        )
        response = await model.ainvoke(
            [
                SystemMessage(content=system_prompt),
                HumanMessage(content=user_prompt),
            ]
        )
    except Exception as exc:  # noqa: BLE001 - surface a stable message to admins
        logger.warning("[prompt-optimizer] llm call failed: {}", str(exc)[:300])
        raise ServiceError("提示词优化失败，请稍后重试", 502) from exc
    prompt = _clean(_content_to_text(getattr(response, "content", response)))
    if not prompt:
        raise ServiceError("提示词优化失败：模型返回了空内容", 502)
    return prompt


async def optimize_agent_prompt(
    *,
    name: str,
    description: str,
    system_prompt: str,
) -> str:
    user_prompt = (
        f"名称：{name.strip() or '（未填写）'}\n"
        f"描述：{description.strip() or '（未填写）'}\n"
        f"已有提示词：\n{system_prompt.strip() or '（未填写）'}"
    )
    return await _generate(AGENT_SYSTEM_PROMPT, user_prompt)


async def optimize_scenario_prompt(
    *,
    agent_name: str,
    agent_description: str,
    name: str,
    description: str,
    system_prompt: str,
) -> str:
    user_prompt = (
        f"所属 Agent：{agent_name.strip() or '（未填写）'}\n"
        f"Agent 描述：{agent_description.strip() or '（未填写）'}\n"
        f"场景名称：{name.strip() or '（未填写）'}\n"
        f"场景描述：{description.strip() or '（未填写）'}\n"
        f"已有提示词：\n{system_prompt.strip() or '（未填写）'}"
    )
    return await _generate(SCENARIO_SYSTEM_PROMPT, user_prompt)


async def optimize_agent_tool_description(
    *,
    agent_name: str,
    agent_description: str,
    scenario_name: str,
    scenario_description: str,
    scenario_prompt: str,
    tools: list[tuple[str, str]],
    apps: list[tuple[str, str]],
) -> str:
    tools_text = "\n".join(f"- {title}：{desc or '无说明'}" for title, desc in tools) or "（无）"
    apps_text = "\n".join(f"- {name}：{desc or '无说明'}" for name, desc in apps) or "（无）"
    user_prompt = (
        f"所属 Agent：{agent_name}（{agent_description or '无描述'}）\n"
        f"场景名称：{scenario_name}\n"
        f"场景描述：{scenario_description or '无'}\n"
        f"场景提示词：\n{scenario_prompt or '无'}\n"
        f"已绑定工具：\n{tools_text}\n"
        f"已绑定应用：\n{apps_text}"
    )
    try:
        return await _generate(AGENT_TOOL_DESCRIPTION, user_prompt)
    except ServiceError as exc:
        if "空内容" in exc.message:
            raise ServiceError("工具说明生成失败：模型返回了空内容", 502) from exc
        raise ServiceError("工具说明生成失败，请稍后重试", 502) from exc