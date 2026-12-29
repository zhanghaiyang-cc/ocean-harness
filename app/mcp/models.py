"""MCP tool contract: one explicit registry shared by listing and execution.

The registry stores code-defined tools; scenario bindings reference tool ids by
string, so no database migration is needed when a tool is added or removed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from loguru import logger

from app.mcp.result_modes import effective_result_mode

McpToolHandler = Callable[[dict[str, Any] | None], Awaitable[dict[str, Any]]]

CAPABILITY_TYPE_MCP_TOOL = "mcp_tool"
CAPABILITY_TYPE_HANDLER = "handler"
_VALID_CAPABILITY_TYPES = {CAPABILITY_TYPE_MCP_TOOL, CAPABILITY_TYPE_HANDLER}

PLUGIN_TYPE_GATEKEEPER = "gatekeeper"
PLUGIN_TYPE_REPLY_FINALIZER = "reply_finalizer"
_VALID_PLUGIN_TYPES = {
    PLUGIN_TYPE_GATEKEEPER,
    PLUGIN_TYPE_REPLY_FINALIZER,
}

PIPELINE_PLUGIN_SLOT_ORDER: tuple[str, ...] = (
    PLUGIN_TYPE_GATEKEEPER,
    PLUGIN_TYPE_REPLY_FINALIZER,
)

ORIGIN_CODE = "code"
ORIGIN_KNOWLEDGE_BASE = "knowledge_base"
ORIGIN_EXTERNAL_MCP = "external_mcp"
ORIGIN_BUILTIN_MCP = "builtin_mcp"
ORIGIN_TENANT_PLUGIN = "tenant_plugin"
ORIGIN_AGENT_SCENARIO = "agent_scenario"
ORIGIN_A2A_AGENT = "a2a_agent"

OUTPUT_CHANNEL_ASYNC_TASK = "async_task"
OUTPUT_CHANNEL_SSE = "sse"
OUTPUT_CHANNEL_UNIVERSAL = "universal"
_VALID_OUTPUT_CHANNELS = {"", OUTPUT_CHANNEL_ASYNC_TASK, OUTPUT_CHANNEL_SSE, OUTPUT_CHANNEL_UNIVERSAL}
_VALID_RESULT_MODES = {"reference", "passthrough"}

# How a tool delivers its eventual result to the user. This is a tool-declared
# capability; the pipeline only reads the declaration, never knows the business.
RESULT_NOTIFY_APP = "app"
RESULT_NOTIFY_APP_EMAIL = "app_email"
_VALID_RESULT_NOTIFY = {"", RESULT_NOTIFY_APP, RESULT_NOTIFY_APP_EMAIL}
RESULT_NOTIFY_LABELS: dict[str, str] = {
    RESULT_NOTIFY_APP: "App 站内通知",
    RESULT_NOTIFY_APP_EMAIL: "App 站内通知 + 邮件",
}

# Pipeline run modes referenced by tool declarations (``forbidden_in_modes``).
EXECUTION_MODE_CHAT = "chat"
EXECUTION_MODE_SCHEDULED_TASK = "scheduled_task"


class McpToolDefinitionError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class McpToolDefinition:
    id: str
    title: str
    description: str
    remark: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    handler: McpToolHandler
    # Admin-managed runtime settings (API keys etc.). Never exposed to the LLM.
    config_schema: dict[str, Any] | None = None
    # Several tools may share one settings row (e.g. one provider API key).
    config_key: str = ""
    result_mode: str = "reference"
    read_only: bool = False
    capability_type: str = CAPABILITY_TYPE_MCP_TOOL
    plugin_type: str = ""
    fallback_only: bool = False
    hidden_from_search: bool = False
    deterministic_arguments: bool = False
    # Ops/admin tools act across scenarios; their own scenario_id filter must
    # never be overwritten with the operator scenario's id.
    cross_scenario: bool = False
    is_pipeline_default: bool = False
    output_channel: str = ""
    # Declared result-delivery capability of an async tool. Empty means the tool
    # has no way to proactively reach the user once it returns.
    result_notify: str = ""
    # Execution modes in which this tool must not run (e.g. prevent a tool from
    # recursing when the pipeline is itself executing a scheduled task). The
    # pipeline only reads the declaration; it never hard-codes tool names.
    forbidden_in_modes: tuple[str, ...] = ()
    origin: str = "code"
    origin_name: str = ""
    # Explicit opt-in: the executor may run this tool concurrently with other
    # parallel-safe steps. Only meaningful together with read_only=True.
    parallel_safe: bool = False

    def to_mcp_spec(self) -> dict[str, Any]:
        annotations: dict[str, Any] = {
            "resultMode": effective_result_mode(self.id, self.result_mode),
            "title": self.title,
            "capabilityId": self.id,
            "remark": self.remark,
            "readOnlyHint": bool(self.read_only),
            "origin": self.origin,
        }
        if self.parallel_safe:
            annotations["parallelSafe"] = True
        if self.fallback_only:
            annotations["fallbackOnly"] = True
        if self.hidden_from_search:
            annotations["hiddenFromSearch"] = True
        if self.deterministic_arguments:
            annotations["deterministicArguments"] = True
        if self.cross_scenario:
            annotations["crossScenario"] = True
        if self.output_channel:
            annotations["outputChannel"] = self.output_channel
        if self.result_notify:
            annotations["resultNotify"] = self.result_notify
        return {
            "name": self.id,
            "description": self.description,
            "inputSchema": deepcopy(self.input_schema),
            "annotations": annotations,
        }

    def to_capability(self) -> dict[str, Any]:
        exposure: dict[str, Any] = {
            "kind": "mcp_tool",
            "id": self.id,
            "call_mode": "system_only" if self.hidden_from_search else "ai_selectable",
            "source": "app.mcp.registry",
            "result_mode": effective_result_mode(self.id, self.result_mode),
        }
        if self.fallback_only:
            exposure["fallback_only"] = True
        if self.hidden_from_search:
            exposure["hidden_from_search"] = True
        return {
            "id": self.id,
            "type": self.capability_type,
            "plugin_type": self.plugin_type,
            "is_pipeline_default": self.is_pipeline_default,
            "output_channel": self.output_channel,
            "name": self.title,
            "description": self.description,
            "remark": self.remark,
            "input_schema": deepcopy(self.input_schema),
            "output_schema": deepcopy(self.output_schema),
            "exposures": [exposure],
        }


def sanitize_arguments(
    schema: dict[str, Any] | None,
    arguments: dict[str, Any] | None,
    *,
    tool_id: str = "",
) -> dict[str, Any] | None:
    """Strict vendor schemas reject unknown keys; drop them before dispatch."""
    if not isinstance(arguments, dict) or not isinstance(schema, dict):
        return arguments
    if schema.get("additionalProperties") is not False:
        return arguments
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return arguments
    dropped = [key for key in arguments if key not in properties]
    if not dropped:
        return arguments
    logger.warning("[mcp] dropped undeclared arguments tool={} keys={}", tool_id, dropped)
    return {key: value for key, value in arguments.items() if key in properties}


class McpToolCollection:
    def __init__(self, tools: Iterable[McpToolDefinition]) -> None:
        ordered: list[McpToolDefinition] = []
        by_id: dict[str, McpToolDefinition] = {}
        for tool in tools:
            if not tool.id:
                raise McpToolDefinitionError("MCP tool id must not be empty")
            if not tool.remark.strip():
                raise McpToolDefinitionError(f"MCP tool remark must not be empty: {tool.id}")
            if tool.id in by_id:
                raise McpToolDefinitionError(f"Duplicate MCP tool id: {tool.id}")
            if tool.result_mode not in _VALID_RESULT_MODES:
                raise McpToolDefinitionError(f"Invalid result mode for {tool.id}: {tool.result_mode}")
            if tool.capability_type not in _VALID_CAPABILITY_TYPES:
                raise McpToolDefinitionError(f"Invalid capability type for {tool.id}")
            if tool.capability_type == CAPABILITY_TYPE_HANDLER and not tool.hidden_from_search:
                raise McpToolDefinitionError(
                    f"{tool.id} is a handler but remains LLM-selectable; set hidden_from_search=True"
                )
            if tool.plugin_type:
                if tool.plugin_type not in _VALID_PLUGIN_TYPES:
                    raise McpToolDefinitionError(f"Invalid plugin_type for {tool.id}: {tool.plugin_type}")
                if tool.capability_type != CAPABILITY_TYPE_HANDLER:
                    raise McpToolDefinitionError(f"{tool.id} has plugin_type but is not a handler")
            if tool.is_pipeline_default:
                if not tool.plugin_type:
                    raise McpToolDefinitionError(f"{tool.id} is a pipeline default without plugin_type")
                if any(
                    other.plugin_type == tool.plugin_type and other.is_pipeline_default
                    for other in by_id.values()
                ):
                    raise McpToolDefinitionError(
                        f"Duplicate pipeline default for plugin_type '{tool.plugin_type}'"
                    )
            if tool.output_channel not in _VALID_OUTPUT_CHANNELS:
                raise McpToolDefinitionError(
                    f"Invalid output_channel for {tool.id}: {tool.output_channel}"
                )
            if tool.result_notify not in _VALID_RESULT_NOTIFY:
                raise McpToolDefinitionError(
                    f"Invalid result_notify for {tool.id}: {tool.result_notify}"
                )
            if not callable(tool.handler):
                raise McpToolDefinitionError(f"MCP tool handler is not callable: {tool.id}")
            by_id[tool.id] = tool
            ordered.append(tool)
        self._tools = tuple(ordered)
        self._by_id = MappingProxyType(by_id)
        self._dynamic_provider: Callable[[], tuple[McpToolDefinition, ...]] | None = None

    def set_dynamic_provider(
        self, provider: Callable[[], tuple[McpToolDefinition, ...]] | None
    ) -> None:
        self._dynamic_provider = provider

    def _dynamic_tools(self) -> tuple[McpToolDefinition, ...]:
        if self._dynamic_provider is None:
            return ()
        known = {tool.id for tool in self._tools}
        items: list[McpToolDefinition] = []
        for tool in self._dynamic_provider():
            if tool.id in known:
                continue
            known.add(tool.id)
            items.append(tool)
        return tuple(items)

    @property
    def tools(self) -> tuple[McpToolDefinition, ...]:
        return self._tools + self._dynamic_tools()

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(tool.id for tool in self.tools)

    def get_definition(self, tool_id: str) -> McpToolDefinition | None:
        definition = self._by_id.get(tool_id)
        if definition is not None:
            return definition
        for tool in self._dynamic_tools():
            if tool.id == tool_id:
                return tool
        return None

    def get_plugin_type(self, tool_id: str) -> str:
        tool = self._by_id.get(tool_id)
        if tool is None:
            tool = next((item for item in self._dynamic_tools() if item.id == tool_id), None)
        return tool.plugin_type if tool else ""

    def is_forbidden_in_mode(self, tool_id: str, mode: str) -> bool:
        """True when the tool declared itself unusable in this execution mode."""
        tool = self._by_id.get(tool_id)
        if tool is None:
            tool = next((item for item in self._dynamic_tools() if item.id == tool_id), None)
        return bool(tool and mode and mode in tool.forbidden_in_modes)

    def get_output_channel(self, tool_id: str) -> str:
        tool = self._by_id.get(tool_id)
        if tool is None:
            tool = next((item for item in self._dynamic_tools() if item.id == tool_id), None)
        return tool.output_channel if tool else ""

    def list_ids_by_plugin_type(self, plugin_type: str) -> list[str]:
        return [tool.id for tool in self.tools if tool.plugin_type == plugin_type]

    def get_default_plugin_id(self, plugin_type: str) -> str:
        for tool in self.tools:
            if tool.plugin_type == plugin_type and tool.is_pipeline_default:
                return tool.id
        return ""

    def list_specs(self, *, include_hidden: bool = False) -> list[dict[str, Any]]:
        return [
            tool.to_mcp_spec()
            for tool in self.tools
            if include_hidden or not tool.hidden_from_search
        ]

    def capability_catalog(self) -> list[dict[str, Any]]:
        return [tool.to_capability() for tool in self.tools]

    async def execute(self, tool_id: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        tool = self.get_definition(tool_id)
        if tool is None:
            raise ValueError(f"Unknown MCP tool: {tool_id}")
        return await tool.handler(
            sanitize_arguments(tool.input_schema, arguments, tool_id=tool_id)
        )
