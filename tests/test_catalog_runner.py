from typing import Any

import pytest

from app.pipeline.context import IntentItem, PipelineContext
from app.pipeline.tool_catalog import ToolCatalog, find_spec
from app.pipeline.tool_runner import ToolRunner

EXT_WEB_SEARCH = "ext_test_web_search"


@pytest.fixture(autouse=True)
async def _ext_search_tool():
    from conftest import ext_row_from_hub, install_ext_definitions
    from fastmcp import FastMCP

    from mcp_hub.registry import register_definitions
    from mcp_hub.search.web_search import WEB_SEARCH

    mcp = FastMCP("ext-fixture")
    register_definitions(mcp, (WEB_SEARCH,))
    tool = (await mcp.list_tools())[0]
    await install_ext_definitions([ext_row_from_hub(tool)])

class FakeScenarioToolService:
    def __init__(self, ids: list[str]) -> None:
        self.ids = ids

    async def list_bound_tool_ids(self, _scenario_id: str) -> list[str]:
        return list(self.ids)


class FakeConfigService:
    def __init__(self, configured: set[str]) -> None:
        self.configured = configured

    async def configured_ids(self, tool_ids: list[str]) -> set[str]:
        return {tool_id for tool_id in tool_ids if tool_id in self.configured}


class FakeExecutor:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def prepare_arguments(self, spec, **kwargs):
        return {"text": kwargs["user_message"]}

    async def execute_with_arguments(self, spec, arguments, *, selected_tool, scenario_id=""):
        self.calls.append({"spec": spec["name"], "arguments": arguments, "tool": selected_tool})
        return {
            "tool_name": spec["name"],
            "description": spec.get("description", ""),
            "status": "success",
            "usable": True,
            "result_mode": spec.get("annotations", {}).get("resultMode", "reference"),
            "arguments": arguments,
            "content": str(arguments.get("text") or ""),
            "structured_content": {"text": arguments.get("text")},
            "error_reason": "",
            "reason": "",
        }


def _ctx() -> PipelineContext:
    return PipelineContext(scenario_id="scn", session_id="conv", user_message="ping")


async def test_catalog_hides_tools_missing_required_config() -> None:
    service = FakeScenarioToolService([EXT_WEB_SEARCH, "web_fetch"])
    catalog = ToolCatalog(service, config_service=FakeConfigService(set()))
    ctx = _ctx()

    candidates = await catalog.load(ctx)

    assert {spec["name"] for spec in candidates} == {"web_fetch"}
    entry = [item for item in ctx.route_trace if item["stage"] == "tool_catalog"][-1]
    assert entry["unconfigured_tools"] == [EXT_WEB_SEARCH]


async def test_catalog_keeps_configured_tools() -> None:
    service = FakeScenarioToolService([EXT_WEB_SEARCH, "web_fetch"])
    catalog = ToolCatalog(service, config_service=FakeConfigService({EXT_WEB_SEARCH}))
    ctx = _ctx()

    candidates = await catalog.load(ctx)

    assert {spec["name"] for spec in candidates} == {EXT_WEB_SEARCH, "web_fetch"}
    entry = [item for item in ctx.route_trace if item["stage"] == "tool_catalog"][-1]
    assert entry["unconfigured_tools"] == []


async def test_catalog_degrades_open_without_config_service() -> None:
    service = FakeScenarioToolService([EXT_WEB_SEARCH])
    catalog = ToolCatalog(service)
    ctx = _ctx()

    candidates = await catalog.load(ctx)

    assert {spec["name"] for spec in candidates} == {EXT_WEB_SEARCH}


async def test_runner_executes_primary_intent_and_stamps_result() -> None:
    service = FakeScenarioToolService(["web_fetch"])
    catalog = ToolCatalog(service)
    ctx = _ctx()
    candidates = await catalog.load(ctx)
    executor = FakeExecutor()
    runner = ToolRunner(executor, catalog)
    intents = [IntentItem(intent_type="web_fetch", tool_id="web_fetch", route_action="call_tool")]
    executed, results = await runner.run(ctx, intents, candidates)
    assert len(executed) == 1
    assert results[0]["intent_type"] == "web_fetch"
    assert results[0]["intent_index"] == 0
    assert executor.calls[0]["spec"] == "web_fetch"


async def test_runner_skips_when_primary_is_not_call_tool() -> None:
    service = FakeScenarioToolService(["web_fetch"])
    catalog = ToolCatalog(service)
    ctx = _ctx()
    candidates = await catalog.load(ctx)
    runner = ToolRunner(FakeExecutor(), catalog)
    intents = [IntentItem(intent_type="chat", route_action="direct_reply", direct_reply="hi")]
    executed, results = await runner.run(ctx, intents, candidates)
    assert executed == [] and results == []


async def test_all_plugin_slots_stay_out_of_business_candidates() -> None:
    service = FakeScenarioToolService(
        [
            "web_fetch",
            "pipeline_default_gatekeeper",
            "pipeline_default_reply_finalizer",
            "pipeline_default_reply_finalizer_sse",
        ]
    )
    catalog = ToolCatalog(service)
    ctx = _ctx()
    candidates = await catalog.load(ctx)

    assert {spec["name"] for spec in candidates} == {"web_fetch"}
    assert set(ctx.pipeline_slots) == {"gatekeeper", "reply_finalizer"}


async def test_execute_step_returns_duration_and_retry_count() -> None:
    service = FakeScenarioToolService(["web_fetch"])
    catalog = ToolCatalog(service)
    ctx = _ctx()
    candidates = await catalog.load(ctx)
    runner = ToolRunner(FakeExecutor(), catalog)
    spec = find_spec(candidates, "web_fetch")
    assert spec is not None
    intent = IntentItem(
        intent_type="s1", tool_id="web_fetch", route_action="call_tool"
    )

    arguments = await runner.prepare_step_arguments(ctx, spec, intent)
    result = await runner.execute_step(ctx, spec, intent, arguments=arguments)

    assert result["status"] == "success"
    assert "duration_ms" in result
    assert result["retry_count"] == 0
