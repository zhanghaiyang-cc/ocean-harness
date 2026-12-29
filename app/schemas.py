from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.limits import ChatMessageText
from app.core.timeutils import UtcDateTime


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ------------------------------------------------------------------ auth
class LoginRequest(BaseModel):
    username: str
    password: str


class UserOut(ORMModel):
    id: int
    username: str
    display_name: str
    role: str
    is_superuser: bool
    permissions: list[str] = Field(default_factory=list)
    agent_scope: list[str] | None = None


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserOut


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


class UpdateProfileRequest(BaseModel):
    display_name: str


# ------------------------------------------------------------------ agents
class AgentCreate(BaseModel):
    name: str
    description: str = ""
    system_prompt: str = ""
    model: str = ""
    temperature: float = 0.2
    is_active: bool = True
    extra: dict[str, Any] | None = None


class AgentUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    system_prompt: str | None = None
    model: str | None = None
    temperature: float | None = None
    is_active: bool | None = None
    extra: dict[str, Any] | None = None


class AgentOut(ORMModel):
    id: str
    name: str
    description: str
    system_prompt: str
    model: str
    temperature: float
    is_active: bool
    created_at: UtcDateTime
    updated_at: UtcDateTime
    scenario_count: int = 0


class AgentList(BaseModel):
    items: list[AgentOut]
    total: int


class PromptOptimizeRequest(BaseModel):
    name: str = ""
    description: str = ""
    system_prompt: str = ""


class ScenarioPromptOptimizeRequest(PromptOptimizeRequest):
    agent_id: str = ""


class PromptOptimizeOut(BaseModel):
    system_prompt: str


class ExposeDescriptionOut(BaseModel):
    description: str


# ------------------------------------------------------------------ scenarios
class ScenarioMemoryIn(BaseModel):
    enabled: bool = True
    denied_categories: list[str] | None = None


class ScenarioMemoryOut(BaseModel):
    enabled: bool = True
    denied_categories: list[str] = Field(default_factory=list)


class ScenarioDisplayIn(BaseModel):
    enabled: bool = False


class ScenarioDisplayOut(BaseModel):
    enabled: bool = False


class ScenarioTerminalIn(BaseModel):
    mode: Literal["off", "refuse", "handoff"] = "off"


class ScenarioTerminalOut(BaseModel):
    mode: str = "off"


class ScenarioReplyFormatIn(BaseModel):
    format: Literal["normal", "md", "json"] = "normal"


class ScenarioReplyFormatOut(BaseModel):
    format: str = "normal"


class ScenarioCounterpartIn(BaseModel):
    type: Literal["person", "organization", "any"] = "person"
    organization_source: Literal[
        "person", "scenario_default", "init_api", "request", "dialogue"
    ] = "init_api"
    default_enterprise_id: str = ""


class ScenarioCounterpartOut(BaseModel):
    type: str = "person"
    organization_source: str = "person"
    default_enterprise_id: str = ""


class ScenarioMcpExposeIn(BaseModel):
    enabled: bool = False
    title: str = ""
    description: str = ""


class ScenarioMcpExposeOut(BaseModel):
    enabled: bool = False
    title: str = ""
    description: str = ""
    tool_slug: str = ""
    tool_ids: list[str] = Field(default_factory=list)
    generated_at: str = ""


class ScenarioA2aExposeIn(BaseModel):
    enabled: bool = False
    title: str = ""
    description: str = ""


class ScenarioA2aExposeOut(BaseModel):
    enabled: bool = False
    title: str = ""
    description: str = ""
    agent_slug: str = ""
    generated_at: str = ""


class ScenarioCreate(BaseModel):
    agent_id: str
    name: str
    description: str = ""
    system_prompt: str = ""
    welcome_message: str = ""
    is_active: bool = True
    extra: dict[str, Any] | None = None
    pipeline_slots: dict[str, str] = Field(default_factory=dict)
    memory: ScenarioMemoryIn | None = None
    display: ScenarioDisplayIn | None = None
    mcp_expose: ScenarioMcpExposeIn | None = None
    a2a_expose: ScenarioA2aExposeIn | None = None
    terminal: ScenarioTerminalIn | None = None
    reply_format: ScenarioReplyFormatIn | None = None
    counterpart: ScenarioCounterpartIn | None = None


class ScenarioUpdate(BaseModel):
    agent_id: str | None = None
    name: str | None = None
    description: str | None = None
    system_prompt: str | None = None
    welcome_message: str | None = None
    is_active: bool | None = None
    extra: dict[str, Any] | None = None
    memory: ScenarioMemoryIn | None = None
    display: ScenarioDisplayIn | None = None
    mcp_expose: ScenarioMcpExposeIn | None = None
    a2a_expose: ScenarioA2aExposeIn | None = None
    terminal: ScenarioTerminalIn | None = None
    reply_format: ScenarioReplyFormatIn | None = None
    counterpart: ScenarioCounterpartIn | None = None


class ScenarioOut(ORMModel):
    id: str
    agent_id: str
    name: str
    description: str
    system_prompt: str
    welcome_message: str
    is_active: bool
    created_at: UtcDateTime
    updated_at: UtcDateTime
    agent_name: str = ""
    tool_count: int = 0
    plugin_count: int = 0
    app_count: int = 0
    pipeline_slots: dict[str, str] = Field(default_factory=dict)
    memory: ScenarioMemoryOut = Field(default_factory=ScenarioMemoryOut)
    display: ScenarioDisplayOut = Field(default_factory=ScenarioDisplayOut)
    mcp_expose: ScenarioMcpExposeOut = Field(default_factory=ScenarioMcpExposeOut)
    a2a_expose: ScenarioA2aExposeOut = Field(default_factory=ScenarioA2aExposeOut)
    terminal: ScenarioTerminalOut = Field(default_factory=ScenarioTerminalOut)
    reply_format: ScenarioReplyFormatOut = Field(default_factory=ScenarioReplyFormatOut)
    counterpart: ScenarioCounterpartOut = Field(default_factory=ScenarioCounterpartOut)


class ScenarioList(BaseModel):
    items: list[ScenarioOut]
    total: int


# ------------------------------------------------------------------ skills
class SkillCreate(BaseModel):
    name: str
    description: str = ""
    content: str = ""
    input_schema: dict[str, Any] | None = None
    is_active: bool = True


class SkillUpdate(BaseModel):
    name: str | None = None
    display_name: str | None = None
    description: str | None = None
    content: str | None = None
    input_schema: dict[str, Any] | None = None
    is_active: bool | None = None


class SkillOut(ORMModel):
    id: str
    name: str
    display_name: str | None = None
    description: str
    content: str
    input_schema: dict[str, Any] | None = None
    is_active: bool
    slug: str | None = None
    version: str = ""
    oss_key: str = ""
    sha256: str = ""
    size_bytes: int = 0
    file_name: str = ""
    status: str = "ready"
    status_error: str = ""
    created_at: UtcDateTime
    updated_at: UtcDateTime


class SkillList(BaseModel):
    items: list[SkillOut]
    total: int


class SkillUploadPolicyRequest(BaseModel):
    upload_id: str = Field(min_length=32, max_length=32)
    file_name: str = Field(default="", max_length=255)
    sha256: str = Field(min_length=64, max_length=64)


class SkillUploadPolicyOut(BaseModel):
    host: str
    fields: dict[str, str]
    oss_key: str


class SkillPackageRegisterRequest(BaseModel):
    upload_id: str = Field(min_length=32, max_length=32)
    version: str = Field(min_length=1, max_length=32)
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=1)
    file_name: str = Field(default="", max_length=255)


class SkillPackageRegisterOut(BaseModel):
    skill_id: str
    status: str


class SkillPackageStatusOut(BaseModel):
    skill_id: str
    status: str
    status_error: str = ""


class SkillUpdatePackageRequest(BaseModel):
    upload_id: str = Field(min_length=32, max_length=32)
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=1)
    file_name: str = Field(min_length=1, max_length=255)


class SkillDownloadUrlOut(BaseModel):
    url: str
    file_name: str = ""


# ------------------------------------------------------------------ apps
class AppCreate(BaseModel):
    name: str
    description: str = ""
    planner_rules: str = ""
    tool_ids: list[str] = Field(default_factory=list)
    is_active: bool = True
    sort: int = 0


class AppUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    planner_rules: str | None = None
    tool_ids: list[str] | None = None
    is_active: bool | None = None
    sort: int | None = None


class AppOut(ORMModel):
    id: str
    name: str
    description: str
    planner_rules: str
    tool_ids: list[str] = Field(default_factory=list)
    is_active: bool
    sort: int
    created_at: UtcDateTime
    updated_at: UtcDateTime


class AppList(BaseModel):
    items: list[AppOut]
    total: int


class ScenarioAppBindRequest(BaseModel):
    app_id: str
    sort: int = 0


class ScenarioAppToggleRequest(BaseModel):
    is_enabled: bool


class ScenarioAppOut(BaseModel):
    id: int
    scenario_id: str
    app_id: str
    name: str
    description: str
    tool_count: int = 0
    is_enabled: bool
    sort: int


class ScenarioAppList(BaseModel):
    items: list[ScenarioAppOut]


# ------------------------------------------------------------------ tools
class ToolBindingCreate(BaseModel):
    tool_id: str
    slot: str = ""
    stage: str = "execute"
    sort: int = 0


class ToolBindingOut(BaseModel):
    id: int
    scenario_id: str
    tool_id: str
    title: str = ""
    description: str = ""
    plugin_type: str = ""
    slot: str = ""
    capability_type: str = ""
    is_pipeline_default: bool = False
    output_channel: str = ""
    hidden_from_search: bool = False
    result_mode: str = ""
    stage: str = ""
    sort: int = 0
    is_enabled: bool = True
    stale: bool = False
    app_id: str = ""
    claimed_from_manual: bool = False


class ToolBindingList(BaseModel):
    items: list[ToolBindingOut]


class ToolCatalogOut(BaseModel):
    items: list[dict[str, Any]]
    slots: list[dict[str, Any]]
    all_tags: list[str] = Field(default_factory=list)


class A2aCandidateOut(BaseModel):
    scenario_id: str
    scenario_name: str
    agent_id: str
    agent_name: str
    title: str = ""
    description: str = ""
    agent_slug: str = ""
    tool_id: str = ""


class A2aBindingConfigIn(BaseModel):
    default_reasoning_level: str = ""


class A2aBindingConfigOut(BaseModel):
    default_reasoning_level: str = ""


class ToolResultModeUpdate(BaseModel):
    result_mode: str = ""


class ToolResultModeOut(BaseModel):
    tool_id: str
    result_mode: str = ""


class ToolTagsUpdate(BaseModel):
    tags: list[str] = Field(default_factory=list)


class ToolTagsOut(BaseModel):
    tool_id: str
    tags: list[str] = Field(default_factory=list)


class ToolTagRename(BaseModel):
    old_tag: str
    new_tag: str


class ToolTagRenameOut(BaseModel):
    old_tag: str
    new_tag: str
    affected_tools: list[str] = Field(default_factory=list)


class ToolConfigOut(BaseModel):
    tool_id: str
    configured: bool
    config_schema: dict[str, Any] = Field(default_factory=dict)
    hint: str = ""
    values: dict[str, Any] = Field(default_factory=dict)


class ToolConfigUpdate(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)


class PipelineDefaultsResult(BaseModel):
    created: list[ToolBindingOut]
    already_bound: list[ToolBindingOut]
    missing_default_slots: list[str]
    total: int


# ------------------------------------------------- external mcp servers
class McpServerCreate(BaseModel):
    name: str
    display_name: str = ""
    base_url: str
    transport: Literal["streamable_http", "sse"] = "streamable_http"
    description: str = ""
    headers: dict[str, str] | None = None


class McpServerUpdate(BaseModel):
    name: str | None = None
    display_name: str | None = None
    base_url: str | None = None
    transport: Literal["streamable_http", "sse"] | None = None
    description: str | None = None
    headers: dict[str, str] | None = None
    is_active: bool | None = None


class McpServerToolOut(BaseModel):
    id: int
    server_id: str
    remote_name: str
    tool_id: str
    title: str
    description: str
    input_schema: dict[str, Any] | None = None
    enabled: bool
    parallel_safe: bool = False
    stale: bool


class McpServerOut(BaseModel):
    id: str
    name: str
    display_name: str = ""
    tool_slug: str
    description: str
    base_url: str
    base_url_masked: str = ""
    transport: str = "streamable_http"
    headers_hint: str
    auth_type: str = ""
    auth_status: str = ""
    oauth_scope: str = ""
    oauth_expires_at: UtcDateTime | None = None
    authorize_url: str = ""
    tool_count: int
    enabled_count: int = 0
    last_sync_at: UtcDateTime | None = None
    last_error: str
    is_active: bool
    is_builtin: bool = False
    is_zipkit: bool = False
    created_at: UtcDateTime
    updated_at: UtcDateTime
    tools: list[McpServerToolOut] = Field(default_factory=list)


class McpServerList(BaseModel):
    items: list[McpServerOut]
    total: int


class McpServerToolToggle(BaseModel):
    enabled: bool | None = None
    parallel_safe: bool | None = None


# ------------------------------------------------------------------ end users
class EndUserOut(ORMModel):
    id: str
    external_ref: str | None = None
    api_key_id: str | None = None
    api_key_name: str = ""
    basic_info: dict[str, Any] | None = None
    profile: str = ""
    created_at: UtcDateTime
    updated_at: UtcDateTime
    session_count: int = 0
    agent_ids: list[str] = Field(default_factory=list)
    agent_names: list[str] = Field(default_factory=list)
    account: EndUserAccountOut | None = None


class EndUserAccountOut(BaseModel):
    nickname: str = ""
    email: str = ""
    phone: str = ""
    status: str = "active"
    last_login_at: UtcDateTime | None = None
    allowed_agent_ids: list[str] | None = None
    allowed_scenario_ids: list[str] | None = None
    allowed_provider_keys: list[str] | None = None
    inherited_agent_ids: list[str] = Field(default_factory=list)
    cancelled_at: UtcDateTime | None = None
    original_email: str = ""


class EndUserCreate(BaseModel):
    id: str = ""
    basic_info: dict[str, Any] | None = None
    profile: str = ""


class EndUserUpdate(BaseModel):
    basic_info: dict[str, Any] | None = None
    profile: str | None = None
    allowed_agent_ids: list[str] | None = None
    allowed_scenario_ids: list[str] | None = None
    allowed_provider_keys: list[str] | None = None


class EndUserList(BaseModel):
    items: list[EndUserOut]
    total: int


# ------------------------------------------------------------------ enterprises
class EnterpriseCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    external_ref: str = ""
    api_key_id: str = ""
    industry: str = ""
    scale: str = ""
    location: str = ""
    website: str = ""
    description: str = ""
    extra: dict[str, Any] | None = None


class EnterpriseUpdate(BaseModel):
    name: str | None = None
    external_ref: str | None = None
    industry: str | None = None
    scale: str | None = None
    location: str | None = None
    website: str | None = None
    description: str | None = None
    extra: dict[str, Any] | None = None


class EnterpriseOut(BaseModel):
    id: str
    api_key_id: str = ""
    api_key_name: str = ""
    external_ref: str = ""
    name: str
    industry: str = ""
    scale: str = ""
    location: str = ""
    website: str = ""
    description: str = ""
    binding_count: int = 0
    created_at: UtcDateTime
    updated_at: UtcDateTime


class EnterpriseList(BaseModel):
    items: list[EnterpriseOut]
    total: int


class EnterpriseBindingCreate(BaseModel):
    user_id: str = Field(min_length=1, max_length=36)
    role: str = ""
    department: str = ""
    contact_info: dict[str, Any] | None = None
    is_primary: bool = False
    source: str = "admin"


class EnterpriseBindingUpdate(BaseModel):
    role: str | None = None
    department: str | None = None
    contact_info: dict[str, Any] | None = None
    is_primary: bool | None = None


class EnterpriseBindingOut(BaseModel):
    id: str
    user_id: str
    user_ref: str = ""
    user_name: str = ""
    enterprise_id: str
    enterprise_name: str = ""
    role: str = ""
    department: str = ""
    contact_info: dict[str, Any] = Field(default_factory=dict)
    is_primary: bool = False
    source: str = ""
    created_at: UtcDateTime
    updated_at: UtcDateTime


class EnterpriseBindingList(BaseModel):
    items: list[EnterpriseBindingOut]
    total: int


class EndUserEnterpriseCreate(BaseModel):
    enterprise_id: str = Field(min_length=1, max_length=36)
    role: str = ""
    department: str = ""
    contact_info: dict[str, Any] | None = None
    is_primary: bool = False
    source: str = "admin"


class EndUserMemoryInfoItem(BaseModel):
    key: str
    label: str
    value: Any


class EndUserMemoryItem(BaseModel):
    id: str
    content: str
    category: str = "none"
    created_at: UtcDateTime
    updated_at: UtcDateTime


class EndUserMemoryOut(BaseModel):
    user_id: str
    basic_info: list[EndUserMemoryInfoItem] = Field(default_factory=list)
    profile_items: list[EndUserMemoryItem] = Field(default_factory=list)
    profile_text: str = ""
    updated_at: UtcDateTime


class EndUserMemoryInfoDelete(BaseModel):
    deleted: bool = True
    field: str
    removed: list[str] = Field(default_factory=list)
    basic_info: list[EndUserMemoryInfoItem] = Field(default_factory=list)


class EndUserMemoryDelete(BaseModel):
    deleted: bool = True
    memory_id: str
    profile_text: str = ""


class EndUserMemoryClear(BaseModel):
    deleted: bool = True
    user_id: str


# ------------------------------------------------------------------ sessions
class SessionOut(ORMModel):
    id: str
    agent_id: str
    scenario_id: str | None = None
    user_id: str | None = None
    api_key_id: str | None = None
    external_user_id: str
    title: str
    status: str
    last_message_at: UtcDateTime | None = None
    created_at: UtcDateTime
    updated_at: UtcDateTime
    message_count: int = 0
    agent_name: str = ""
    scenario_name: str = ""
    running_run_id: str | None = None
    state_goal: str = ""
    state_status: str = ""
    enterprise_id: str | None = None
    enterprise_name: str = ""


class ChatAttachmentIn(BaseModel):
    key: str
    name: str = ""
    size: int = 0
    content_type: str = ""


class ChatAttachmentOut(BaseModel):
    key: str
    name: str = ""
    size: int = 0
    content_type: str = ""
    kind: str = "file"
    url: str = ""
    expires_at: str | None = None


class MessageOut(ORMModel):
    id: int
    session_id: str
    role: str
    content: str
    content_type: str
    tool_name: str
    trace: dict[str, Any] | None = None
    attachments: list[ChatAttachmentOut] = Field(default_factory=list)
    created_at: UtcDateTime
    usage: dict[str, Any] | None = None
    # 后台展示标注：pending（待消费，仅出现在会话详情中）/ human（人工已发送）
    origin: str = ""

    @field_validator("attachments", mode="before")
    @classmethod
    def _none_attachments(cls, value):
        return value or []


class PipelineRunOut(ORMModel):
    id: int
    public_id: str = ""
    session_id: str
    message_id: int | None = None
    user_message_id: int | None = None
    scenario_id: str | None = None
    pipeline: str
    action: str
    status: str = "done"
    error: str = ""
    request_id: str = ""
    duration_ms: int
    trace_id: str = ""
    route_trace: list[Any] | None = None
    started_at: UtcDateTime | None = None
    finished_at: UtcDateTime | None = None
    created_at: UtcDateTime


class SessionList(BaseModel):
    items: list[SessionOut]
    total: int


class SessionDetail(BaseModel):
    session: SessionOut
    messages: list[MessageOut]
    runs: list[PipelineRunOut]
    state: dict[str, Any] | None = None


class SessionBindUserRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=36)


class SessionTurnOut(BaseModel):
    index: int
    request_id: str = ""
    trace_id: str = ""
    status: str = "reply"
    run_status: str = "done"
    action: str = "reply"
    pipeline: str = ""
    duration_ms: int = 0
    started_at: UtcDateTime | None = None
    run_id: int | None = None
    run_public_id: str = ""
    messages: list[MessageOut] = Field(default_factory=list)
    usage: dict[str, Any] | None = None


class SessionTurnsOut(BaseModel):
    session: SessionOut
    turns: list[SessionTurnOut]
    state: dict[str, Any] | None = None
    total: int = 0
    has_more: bool = False


class TraceObservationOut(BaseModel):
    id: str
    parent_id: str = ""
    type: str = "span"
    name: str = ""
    start_time: UtcDateTime | None = None
    end_time: UtcDateTime | None = None
    latency_ms: int = 0
    level: str = "DEFAULT"
    status_message: str = ""
    model: str = ""
    input: Any = None
    output: Any = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    usage: dict[str, int] = Field(default_factory=dict)
    cost: float = 0.0


class TraceSummaryOut(BaseModel):
    status: str = "reply"
    duration_ms: int = 0
    node_count: int = 0
    tool_calls: int = 0
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    total_cost: float = 0.0


class TurnTraceOut(BaseModel):
    turn_index: int
    trace_id: str
    name: str = "chat_request"
    session_id: str = ""
    user_id: str = ""
    timestamp: UtcDateTime | None = None
    latency_ms: int = 0
    total_cost: float = 0.0
    input: Any = None
    output: Any = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    summary: TraceSummaryOut
    observations: list[TraceObservationOut]


# ------------------------------------------------------------------ chat
class ChatRequest(BaseModel):
    agent_id: str
    message: ChatMessageText
    scenario_id: str = ""
    session_id: str = ""
    user_id: str = ""
    external_user_id: str = ""
    api_key_id: str = ""
    enterprise_id: str = ""
    attachments: list[ChatAttachmentIn] = Field(default_factory=list)


class ChatUserResolveRequest(BaseModel):
    user_id: str
    api_key_id: str = ""


class ChatUserResolveResponse(BaseModel):
    user_id: str
    external_ref: str = ""
    api_key_id: str = ""
    created: bool = False


class ChatScopeOut(BaseModel):
    id: str
    name: str


class ChatScopeList(BaseModel):
    items: list[ChatScopeOut] = Field(default_factory=list)


class ChatResponse(BaseModel):
    session_id: str
    user_id: str = ""
    user_created: bool = False
    message_ids: list[int]
    reply: str
    action: str
    segments: list[dict[str, Any]]
    trace: list[dict[str, Any]]
    duration_ms: int
    scenario_id: str = ""
    pipeline: str = ""
    request_id: str = ""
    trace_id: str = ""
    usage: dict[str, Any] = Field(default_factory=dict)
    terminal: dict[str, Any] | None = None
    enterprise_id: str = ""


class ChatRunStartOut(BaseModel):
    run_id: str
    session_id: str
    user_id: str = ""
    user_created: bool = False
    status: str = "running"
    last_seq: int = 0
    stream_url: str = ""
    enterprise_id: str = ""


class ChatRunOut(BaseModel):
    run_id: str
    session_id: str
    agent_id: str = ""
    scenario_id: str = ""
    status: str = "running"
    pipeline: str = ""
    action: str = ""
    terminal: dict[str, Any] | None = None
    user_message_id: int | None = None
    message_id: int | None = None
    error: str = ""
    request_id: str = ""
    trace_id: str = ""
    duration_ms: int = 0
    last_seq: int = 0
    started_at: UtcDateTime | None = None
    finished_at: UtcDateTime | None = None
    created_at: UtcDateTime | None = None


# ------------------------------------------------------------------ api keys
class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    allowed_operations: list[str] = Field(default_factory=list)
    allowed_agent_ids: list[str] = Field(default_factory=list)
    allowed_scenario_ids: list[str] = Field(default_factory=list)
    allowed_provider_keys: list[str] = Field(default_factory=list)
    allowed_mcp_tool_ids: list[str] = Field(default_factory=list)
    allowed_skill_ids: list[str] = Field(default_factory=list)
    allowed_knowledge_base_ids: list[str] = Field(default_factory=list)
    allowed_a2a_scenario_ids: list[str] = Field(default_factory=list)
    agent_daily_token_limit: int = Field(default=0, ge=0, le=2_000_000_000)
    relay_daily_token_limit: int = Field(default=0, ge=0, le=2_000_000_000)
    can_control_reasoning: bool = False
    workstation_enabled: bool = False


class ApiKeyUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    allowed_operations: list[str] | None = None
    allowed_agent_ids: list[str] | None = None
    allowed_scenario_ids: list[str] | None = None
    allowed_provider_keys: list[str] | None = None
    allowed_mcp_tool_ids: list[str] | None = None
    allowed_skill_ids: list[str] | None = None
    allowed_knowledge_base_ids: list[str] | None = None
    allowed_a2a_scenario_ids: list[str] | None = None
    agent_daily_token_limit: int | None = Field(default=None, ge=0, le=2_000_000_000)
    relay_daily_token_limit: int | None = Field(default=None, ge=0, le=2_000_000_000)
    can_control_reasoning: bool | None = None
    workstation_enabled: bool | None = None


class ApiKeyOut(ORMModel):
    id: str
    is_system_default: bool = False
    name: str
    key_prefix: str
    is_active: bool
    revoked_at: UtcDateTime | None = None
    allowed_operations: list[str] = Field(default_factory=list)
    allowed_agent_ids: list[str] = Field(default_factory=list)
    allowed_scenario_ids: list[str] = Field(default_factory=list)
    allowed_provider_keys: list[str] = Field(default_factory=list)
    allowed_mcp_tool_ids: list[str] = Field(default_factory=list)
    allowed_skill_ids: list[str] = Field(default_factory=list)
    allowed_knowledge_base_ids: list[str] = Field(default_factory=list)
    allowed_a2a_scenario_ids: list[str] = Field(default_factory=list)
    agent_daily_token_limit: int = 0
    relay_daily_token_limit: int = 0
    can_control_reasoning: bool = False
    workstation_enabled: bool = False
    last_used_at: UtcDateTime | None = None
    created_at: UtcDateTime
    updated_at: UtcDateTime

    @field_validator(
        "allowed_operations",
        "allowed_agent_ids",
        "allowed_scenario_ids",
        "allowed_provider_keys",
        "allowed_mcp_tool_ids",
        "allowed_skill_ids",
        "allowed_knowledge_base_ids",
        "allowed_a2a_scenario_ids",
        mode="before",
    )
    @classmethod
    def _none_to_empty_list(cls, value: Any) -> list[str]:
        return value or []


class ApiKeyCreatedOut(ApiKeyOut):
    key: str


class ApiKeyList(BaseModel):
    default_key_id: str | None = None
    default_key_source: Literal["db", "env", "none"] = "none"
    items: list[ApiKeyOut]
    total: int


# ------------------------------------------------------------------ knowledge
class KnowledgeBaseCreate(BaseModel):
    name: str
    description: str = ""
    mcp_exposed: bool = False


class KnowledgeBaseUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    is_active: bool | None = None
    mcp_exposed: bool | None = None
    top_k: int | None = None
    semantic_ratio: float | None = None
    rerank_provider_key: str | None = None
    llm_provider_key: str | None = None
    chunk_llm_provider_key: str | None = None


class KnowledgeBaseOut(ORMModel):
    id: str
    name: str
    description: str
    tool_id: str
    index_uid: str
    embedding_provider_key: str
    embedding_model_name: str
    embedding_modality: str = ""
    embedding_dim: int
    secondary_embedding_provider_key: str = ""
    secondary_embedding_model_name: str = ""
    secondary_embedding_modality: str = ""
    secondary_embedding_dim: int = 0
    rerank_provider_key: str
    rerank_model_name: str
    llm_provider_key: str
    llm_model_name: str
    chunk_llm_provider_key: str = ""
    chunk_llm_model_name: str = ""
    file_count: int
    chunk_count: int
    top_k: int
    semantic_ratio: float
    reindex_status: str
    reindex_error: str
    is_active: bool
    mcp_exposed: bool = False
    created_at: UtcDateTime
    updated_at: UtcDateTime


class KnowledgeBaseList(BaseModel):
    items: list[KnowledgeBaseOut]
    total: int


class KbFileOut(ORMModel):
    id: str
    kb_id: str
    file_name: str
    ext: str
    size_bytes: int
    sha256: str
    chunk_count: int
    status: str
    stage: str
    total_chunks: int
    done_chunks: int
    error_message: str
    smart_chunk: bool
    chunk_plan: dict[str, Any] | None = None
    plan_error: str
    parse_stats: dict[str, Any] | None = None
    created_at: UtcDateTime


class KbFileList(BaseModel):
    items: list[KbFileOut]
    total: int


class KbSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    top_k: int | None = None
    semantic_ratio: float | None = None


class KbEmbeddingConfigUpdate(BaseModel):
    primary_provider_key: str = ""
    secondary_provider_key: str = ""


class KbFileConfirmRequest(BaseModel):
    discard: list[str] = Field(default_factory=list)


class KbSearchHit(BaseModel):
    content: str
    file_id: str
    file_name: str
    chunk_index: int
    score: float
    retrieval_score: float = 0
    rerank_score: float | None = None
    rank: int = 0
    original_rank: int = 0
    modality: str = "text"
    image_url: str = ""
    image_id: str = ""
    page: int | None = None
    seq: int = 0
    source: str = ""


class KbSearchOut(BaseModel):
    items: list[KbSearchHit]
    count: int
    top_k: int
    semantic_ratio: float
    embedding_model: str
    index_ready: bool
    took_ms: int
    rerank: dict[str, Any] | None = None
    llm_model: str = ""
    answer: str = ""
    answer_missing: bool = False
    answer_fallback: bool = False
    answer_error: str = ""


class KbChunkItem(BaseModel):
    chunk_index: int
    content: str
    modality: str = "text"
    image_url: str = ""


class KbChunkList(BaseModel):
    items: list[KbChunkItem]
    total: int


class KbPreviewBlock(BaseModel):
    kind: str
    text: str = ""
    level: int = 0
    page: int = 0
    sheet: str = ""
    title: str = ""
    language: str = ""
    header: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)


class KbFilePreviewOut(BaseModel):
    file_id: str
    file_name: str
    ext: str
    kind: str = "document"
    blocks: list[KbPreviewBlock] = Field(default_factory=list)
    images: list[str] = Field(default_factory=list)
    truncated: bool = False
    notice: str = ""


# ------------------------------------------------------------------ llm routing
class LlmProviderCreate(BaseModel):
    provider_key: str
    display_name: str = ""
    provider_type: str = "openai_compatible"
    base_url: str
    model_name: str
    api_key: str
    extra_body: dict[str, Any] | None = None
    fixed_temperature: float | None = None
    is_active: bool = True
    remark: str = ""
    relay_enabled: bool = False
    model_type: str = "task"
    model_task: str = ""
    specialized_protocol: str = ""
    embedding_modality: str = ""
    embedding_protocol: str = ""
    context_window_tokens: int = 0
    max_output_tokens: int = 0
    reasoning_supported: bool = False
    reasoning_default: str = ""
    reasoning_param_style: str = ""
    vision_supported: bool = False
    input_price: float | None = None
    output_price: float | None = None


class LlmProviderUpdate(BaseModel):
    provider_key: str | None = None
    display_name: str | None = None
    provider_type: str | None = None
    base_url: str | None = None
    model_name: str | None = None
    api_key: str | None = None
    extra_body: dict[str, Any] | None = None
    fixed_temperature: float | None = None
    is_active: bool | None = None
    remark: str | None = None
    relay_enabled: bool | None = None
    model_type: str | None = None
    model_task: str | None = None
    specialized_protocol: str | None = None
    embedding_modality: str | None = None
    embedding_protocol: str | None = None
    context_window_tokens: int | None = None
    max_output_tokens: int | None = None
    reasoning_supported: bool | None = None
    reasoning_default: str | None = None
    reasoning_param_style: str | None = None
    vision_supported: bool | None = None
    input_price: float | None = None
    output_price: float | None = None


class LlmProviderOut(ORMModel):
    id: int
    provider_key: str
    display_name: str = ""
    provider_type: str
    base_url: str
    model_name: str = ""
    api_key_hint: str
    extra_body: dict[str, Any] = Field(default_factory=dict)
    fixed_temperature: float | None = None
    verified: bool = False
    last_verified_at: UtcDateTime | None = None
    last_latency_ms: int = 0
    last_error: str = ""
    is_active: bool
    remark: str
    relay_enabled: bool = False
    model_type: str = "task"
    model_task: str = ""
    specialized_protocol: str = ""
    embedding_modality: str = ""
    embedding_protocol: str = ""
    embedding_dim: int = 0
    context_window_tokens: int = 0
    catalog_context_window: int = 0
    max_output_tokens: int = 0
    reasoning_supported: bool = False
    reasoning_default: str = ""
    reasoning_param_style: str = ""
    reasoning_style: str = ""
    reasoning_control: str = "none"
    reasoning_supports_levels: bool = False
    vision_supported: bool = False
    input_price: float = 0
    output_price: float = 0
    subscription_plan: str = ""
    created_at: UtcDateTime


class LlmProviderList(BaseModel):
    items: list[LlmProviderOut]
    total: int


class LlmProviderToggle(BaseModel):
    is_active: bool | None = None
    relay_enabled: bool | None = None


class LlmDebugMessage(BaseModel):
    role: str = "user"
    content: str = ""


class LlmDebugChatRequest(BaseModel):
    messages: list[LlmDebugMessage] = Field(default_factory=list)
    model_name: str = ""
    base_url: str = ""
    temperature: float | None = None
    max_tokens: int | None = None
    reasoning_level: str = ""
    reasoning_param_style: str | None = None


class LlmProviderTestRequest(BaseModel):
    model_name: str = ""


class LlmProviderTestOut(BaseModel):
    ok: bool
    latency_ms: int
    model: str
    error: str = ""
    dim: int = 0
    embedding_modality: str = ""
    embedding_protocol: str = ""
    text_ok: bool | None = None
    text_dim: int = 0
    image_ok: bool | None = None
    image_dim: int = 0


class LlmModelPriceOut(BaseModel):
    found: bool
    subscription: bool = False
    vendor: str = ""
    model_name: str = ""
    input_price: float = 0
    output_price: float = 0
    currency: str = "CNY"
    source: str = ""
    updated_at: str = ""
    fx_rate: float = 0
    stale: bool = False
    context_window: int = 0


class LlmBindingCreate(BaseModel):
    call_point: str
    scenario_id: str = ""
    provider_key: str
    model_name: str = ""
    temperature: float | None = None
    extra_body: dict[str, Any] | None = None
    reasoning_level: str = ""
    is_active: bool = True


class LlmBindingUpdate(BaseModel):
    call_point: str | None = None
    scenario_id: str | None = None
    provider_key: str | None = None
    model_name: str | None = None
    temperature: float | None = None
    extra_body: dict[str, Any] | None = None
    reasoning_level: str | None = None
    is_active: bool | None = None


class LlmBindingOut(ORMModel):
    id: int
    call_point: str
    scenario_id: str
    provider_key: str
    model_name: str
    temperature: float | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)
    reasoning_level: str = ""
    is_active: bool
    created_at: UtcDateTime


class LlmBindingList(BaseModel):
    items: list[LlmBindingOut]
    total: int


# ------------------------------------------------------------------ admin users
class AdminUserOut(BaseModel):
    id: int
    username: str
    display_name: str
    role: str
    is_superuser: bool
    is_active: bool
    permissions: list[str] = Field(default_factory=list)
    agent_ids: list[str] = Field(default_factory=list)
    created_at: UtcDateTime
    updated_at: UtcDateTime


class AdminUserList(BaseModel):
    items: list[AdminUserOut]
    total: int


class AdminUserCreate(BaseModel):
    username: str
    password: str
    display_name: str = ""
    is_active: bool = True
    is_superuser: bool = False
    permissions: list[str] = Field(default_factory=list)
    agent_ids: list[str] = Field(default_factory=list)


class AdminUserUpdate(BaseModel):
    display_name: str | None = None
    is_active: bool | None = None
    is_superuser: bool | None = None
    permissions: list[str] | None = None
    agent_ids: list[str] | None = None


class AdminPasswordReset(BaseModel):
    new_password: str


class PermissionItemOut(BaseModel):
    key: str
    label: str
    implies: list[str] = Field(default_factory=list)


class PermissionGroupOut(BaseModel):
    key: str
    label: str
    items: list[PermissionItemOut]


class PermissionCatalogOut(BaseModel):
    items: list[PermissionGroupOut]
    scope_required: list[str]


# ------------------------------------------------------------------ trace scores
class TraceScoreOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    trace_id: str
    request_id: str
    session_id: str
    message_id: int | None
    agent_id: str
    agent_name: str = ""
    scenario_id: str
    scenario_name: str = ""
    pipeline: str
    status: str
    score: int
    outcome_score: int
    retry_score: int
    latency_score: int
    review_score: int
    replan_count: int
    step_total: int
    step_success: int
    step_failed: int
    duration_ms: int
    entry_summary: str
    failed_step_ids: list[str] = Field(default_factory=list)
    reviewer_verdict: dict = Field(default_factory=dict)
    replan_history: list[dict] = Field(default_factory=list)
    created_at: UtcDateTime

    @field_validator("failed_step_ids", "replan_history", mode="before")
    @classmethod
    def _as_list(cls, value: Any) -> list:
        return value or []

    @field_validator("reviewer_verdict", mode="before")
    @classmethod
    def _as_dict(cls, value: Any) -> dict:
        return value or {}


class TraceScoreList(BaseModel):
    items: list[TraceScoreOut]
    total: int


class TraceScoreSummary(BaseModel):
    total: int
    avg_score: float
    by_status: dict[str, int] = Field(default_factory=dict)
    top_entry_reasons: list[dict] = Field(default_factory=list)


# ------------------------------------------------------------------ audit
class LoginLogOut(ORMModel):
    id: int
    username: str
    user_id: int | None
    success: bool
    reason: str
    ip: str
    user_agent: str
    created_at: UtcDateTime


class RequestLogOut(ORMModel):
    id: int
    actor: str
    method: str
    route: str
    path: str
    status_code: int
    duration_ms: int
    ip: str
    user_agent: str
    error: str
    created_at: UtcDateTime


class AuditLogOut(ORMModel):
    id: int
    actor: str
    action: str
    resource_type: str
    resource_id: str
    label: str
    changes: dict[str, Any] | None
    source: str
    created_at: UtcDateTime


class LoginLogList(BaseModel):
    items: list[LoginLogOut]
    total: int


class RequestLogList(BaseModel):
    items: list[RequestLogOut]
    total: int


class AuditLogList(BaseModel):
    items: list[AuditLogOut]
    total: int


# ------------------------------------------------------------------ ip bans
class IpBanCreate(BaseModel):
    ip: str
    # None means permanent.
    duration_seconds: int | None = None
    reason: str = ""


class IpBanDurationUpdate(BaseModel):
    # None means permanent.
    duration_seconds: int | None = None


class IpBanOut(ORMModel):
    id: int
    ip: str
    source: str
    category: str
    level: int | None
    reason: str
    duration_seconds: int | None
    banned_at: UtcDateTime
    expires_at: UtcDateTime | None
    released_at: UtcDateTime | None
    release_reason: str
    created_by: str
    released_by: str
    detail: dict[str, Any] | None
    remaining_seconds: int | None = None


class IpBanList(BaseModel):
    items: list[IpBanOut]
    total: int


# ------------------------------------------------------------------ api request logs
class ApiRequestLogOut(ORMModel):
    id: int
    request_id: str
    created_at: UtcDateTime
    finished_at: UtcDateTime | None = None
    ip: str
    user_agent: str
    device_id: str
    account_user_id: str
    api_key_id: str
    api_key_prefix: str
    auth_method: str
    is_api_key: bool
    terminal: str
    method: str
    route: str
    path: str
    status_code: int
    duration_ms: int
    stream: bool
    signed: bool
    auth_error: str
    model_name: str
    provider_key: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    usage_filled: bool


class ApiRequestLogList(BaseModel):
    items: list[ApiRequestLogOut]
    total: int
