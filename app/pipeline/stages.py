"""Single source of truth for the six-stage ReAct pipeline.

① gatekeeper and ⑥ reply_finalizer are swappable plugin slots; ② candidate_selector,
③ planner, ④ executor and ⑤ reviewer are fixed built-in stages.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.mcp.models import PIPELINE_PLUGIN_SLOT_ORDER

STAGE_GATEKEEPER = "gatekeeper"
STAGE_CANDIDATE_SELECTOR = "candidate_selector"
STAGE_PLANNER = "planner"
STAGE_EXECUTOR = "executor"
STAGE_REVIEWER = "reviewer"
STAGE_REPLY_FINALIZER = "reply_finalizer"


@dataclass(frozen=True, slots=True)
class PipelineStage:
    key: str
    order: int
    mark: str
    title: str
    description: str
    built_in: bool
    implementation: str = ""
    plugin_type: str = ""
    model_call_points: tuple[str, ...] = ()


PIPELINE_STAGES: tuple[PipelineStage, ...] = (
    PipelineStage(
        key=STAGE_GATEKEEPER,
        order=1,
        mark="①",
        title="守门员",
        description="确定性前置规则：短路收口、待补参续接。",
        built_in=False,
        plugin_type=STAGE_GATEKEEPER,
        model_call_points=("gatekeeper",),
    ),
    PipelineStage(
        key=STAGE_CANDIDATE_SELECTOR,
        order=2,
        mark="②",
        title="工具与技能筛选",
        description="在规划前把场景绑定的大量候选收敛为与当前任务相关的子集；本版默认全量直通。",
        built_in=True,
        implementation="candidate_selector",
    ),
    PipelineStage(
        key=STAGE_PLANNER,
        order=3,
        mark="③",
        title="计划器",
        description="把用户请求拆成可执行计划；按需做阶段检查点与续规划，失败节点重规划修复。",
        built_in=True,
        implementation="default_planner",
        model_call_points=("planner", "planner_replan", "planner_checkpoint"),
    ),
    PipelineStage(
        key=STAGE_EXECUTOR,
        order=4,
        mark="④",
        title="执行器",
        description="按依赖与阶段调度：标注 parallelSafe 的只读工具并行执行，其余按计划顺序串行；成功步骤按指纹复用。",
        built_in=True,
        implementation="react_executor",
        model_call_points=("argument_builder", "react_task"),
    ),
    PipelineStage(
        key=STAGE_REVIEWER,
        order=5,
        mark="⑤",
        title="审查器",
        description="步骤规则校验 + 整体语义审查，决定继续循环或收口。",
        built_in=True,
        implementation="react_reviewer",
        model_call_points=("reviewer",),
    ),
    PipelineStage(
        key=STAGE_REPLY_FINALIZER,
        order=6,
        mark="⑥",
        title="回复收口器",
        description="把计划、执行结果与审查结论收口为用户可见回复，并按段交付。",
        built_in=False,
        plugin_type=STAGE_REPLY_FINALIZER,
        model_call_points=("reply_finalizer",),
    ),
)

STAGE_BY_KEY: dict[str, PipelineStage] = {stage.key: stage for stage in PIPELINE_STAGES}
PLUGIN_SLOT_KEYS: tuple[str, ...] = tuple(
    stage.key for stage in PIPELINE_STAGES if stage.plugin_type
)

if PLUGIN_SLOT_KEYS != PIPELINE_PLUGIN_SLOT_ORDER:
    raise RuntimeError(
        "pipeline stages drift from PIPELINE_PLUGIN_SLOT_ORDER: "
        f"{PLUGIN_SLOT_KEYS} != {PIPELINE_PLUGIN_SLOT_ORDER}"
    )


def stage_display_title(key: str) -> str:
    stage = STAGE_BY_KEY.get(key)
    return f"{stage.mark} {stage.title}" if stage else key