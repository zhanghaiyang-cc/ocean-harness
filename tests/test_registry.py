from app.mcp.models import PLUGIN_TYPE_GATEKEEPER, PLUGIN_TYPE_REPLY_FINALIZER, sanitize_arguments
from app.mcp.registry import MCP_TOOLS

RETIRED_PLUGIN_IDS = {
    "pipeline_default_planner",
    "pipeline_default_tool_selector",
    "pipeline_default_reviewer",
}


def test_registry_contains_core_tools() -> None:
    expected = {
        "web_fetch",
        "pipeline_default_gatekeeper",
        "pipeline_default_reply_finalizer",
        "pipeline_default_reply_finalizer_sse",
    }
    assert expected.issubset(set(MCP_TOOLS.ids))


def test_retired_stage_plugins_are_not_registered() -> None:
    assert RETIRED_PLUGIN_IDS.isdisjoint(set(MCP_TOOLS.ids))


def test_each_swappable_slot_has_exactly_one_default_plugin() -> None:
    for slot in (PLUGIN_TYPE_GATEKEEPER, PLUGIN_TYPE_REPLY_FINALIZER):
        default_id = MCP_TOOLS.get_default_plugin_id(slot)
        assert default_id, f"slot {slot} has no default plugin"
        assert MCP_TOOLS.get_plugin_type(default_id) == slot


def test_plugins_are_hidden_handlers() -> None:
    for tool in MCP_TOOLS.tools:
        if not tool.plugin_type:
            continue
        assert tool.capability_type == "handler"
        assert tool.hidden_from_search is True


def test_default_finalizer_is_sse() -> None:
    default_id = MCP_TOOLS.get_default_plugin_id(PLUGIN_TYPE_REPLY_FINALIZER)
    assert default_id == "pipeline_default_reply_finalizer_sse"
    assert MCP_TOOLS.get_output_channel(default_id) == "sse"


def test_sanitize_arguments_drops_unknown_keys_for_strict_schema() -> None:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"query": {"type": "string"}},
    }

    assert sanitize_arguments(schema, {"query": "q", "session_id": "s"}) == {"query": "q"}
    assert sanitize_arguments(schema, {"query": "q"}) == {"query": "q"}


def test_sanitize_arguments_keeps_args_when_schema_is_permissive() -> None:
    permissive = {"type": "object", "properties": {"query": {"type": "string"}}}
    extra_allowed = {
        "type": "object",
        "additionalProperties": True,
        "properties": {"query": {"type": "string"}},
    }

    assert sanitize_arguments(permissive, {"query": "q", "session_id": "s"}) == {
        "query": "q",
        "session_id": "s",
    }
    assert sanitize_arguments(extra_allowed, {"query": "q", "x": 1}) == {"query": "q", "x": 1}