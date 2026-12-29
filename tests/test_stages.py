from app.mcp.models import PIPELINE_PLUGIN_SLOT_ORDER
from app.pipeline.stages import (
    PIPELINE_STAGES,
    PLUGIN_SLOT_KEYS,
    STAGE_BY_KEY,
    stage_display_title,
)
from app.services.tool_bindings import ScenarioToolService


def test_stage_order_matches_six_stage_pipeline() -> None:
    assert [stage.key for stage in PIPELINE_STAGES] == [
        "gatekeeper",
        "candidate_selector",
        "planner",
        "executor",
        "reviewer",
        "reply_finalizer",
    ]
    assert [stage.built_in for stage in PIPELINE_STAGES] == [
        False,
        True,
        True,
        True,
        True,
        False,
    ]
    assert PLUGIN_SLOT_KEYS == PIPELINE_PLUGIN_SLOT_ORDER == (
        "gatekeeper",
        "reply_finalizer",
    )


def test_builtin_stage_implementations() -> None:
    assert STAGE_BY_KEY["candidate_selector"].implementation == "candidate_selector"
    assert STAGE_BY_KEY["planner"].implementation == "default_planner"
    assert STAGE_BY_KEY["executor"].implementation == "react_executor"
    assert STAGE_BY_KEY["reviewer"].implementation == "react_reviewer"
    assert stage_display_title("candidate_selector") == "② 工具与技能筛选"
    assert stage_display_title("planner") == "③ 计划器"
    assert stage_display_title("reply_finalizer") == "⑥ 回复收口器"


def test_slot_catalog_exposes_builtin_and_plugin_stages() -> None:
    slots = ScenarioToolService(None).slot_catalog()  # type: ignore[arg-type]
    assert [slot["key"] for slot in slots] == [stage.key for stage in PIPELINE_STAGES]
    assert [slot["built_in"] for slot in slots] == [stage.built_in for stage in PIPELINE_STAGES]
    builtin = {slot["key"] for slot in slots if slot["built_in"]}
    assert builtin == {"candidate_selector", "planner", "executor", "reviewer"}
    plugin_slots = {slot["key"]: slot for slot in slots if not slot["built_in"]}
    assert set(plugin_slots) == {"gatekeeper", "reply_finalizer"}
    assert plugin_slots["reply_finalizer"]["default_plugin_id"] == (
        "pipeline_default_reply_finalizer_sse"
    )
    assert all(not slot["plugin_ids"] for slot in slots if slot["built_in"])