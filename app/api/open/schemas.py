from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.core.limits import ChatMessageText
from app.core.timeutils import UtcDateTime


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class OpenHealthResponse(CamelModel):
    status: str = "ok"
    app: str = ""
    env: str = ""
    server_time: str = ""


class OpenAttachmentIn(CamelModel):
    key: str = Field(min_length=1, max_length=512, description="上传接口返回的附件 key")
    name: str = Field(default="", max_length=128)
    size: int = 0
    content_type: str = Field(default="", max_length=128)


class OpenUploadedAttachment(CamelModel):
    key: str
    name: str = ""
    content_type: str = ""
    size: int = 0
    kind: str = "file"
    url: str = ""
    expires_at: str | None = None


ReasoningLevel = Literal["off", "low", "medium", "high"]


class OpenAgentChatRequest(CamelModel):
    agent_id: str = Field(min_length=1, max_length=64, description="Agent ID")
    role_id: str = Field(min_length=1, max_length=64, description="场景 ID（roleId）")
    user_id: str = Field(min_length=1, max_length=64, description="业务方用户唯一标识")
    message: ChatMessageText = Field(default="", description="用户消息，可与附件二选一")
    session_id: str = Field(default="", description="续聊时传上一轮返回的 sessionId")
    reasoning_level: ReasoningLevel | None = Field(
        default=None,
        description=(
            "本轮思考强度：off / low / medium / high；省略或 null 沿用模型配置。"
            "模型已设置显式思考强度时以模型配置为准，此字段不生效；仅模型思考控制为「默认」时生效。"
            "传入该字段需要 API Key 具备「允许控制思考强度」权限，否则返回 403"
            "「思考模式不可变」。"
        ),
    )
    attachments: list[OpenAttachmentIn] = Field(
        default_factory=list, description="先调用 /agent/attachments 上传后回填"
    )
    enterprise_id: str = Field(
        default="",
        max_length=36,
        description=(
            "可选：本轮对话对面企业 ID。场景启用企业客户且用户绑定多家企业时用于指定企业；"
            "省略时按会话已记录企业、场景默认企业、用户主绑定依次兜底。"
        ),
    )
    replace_message_id: int | None = Field(
        default=None,
        ge=1,
        description=(
            "可选：编辑并重发。传会话中最后一条尚未回复的用户消息 id，"
            "本轮会把该消息原地更新为新内容后重新执行，不新增用户消息；"
            "省略时按普通新消息追加。"
        ),
    )


class OpenSegment(CamelModel):
    segment_id: str = ""
    intent_type: str = ""
    action: str = ""
    reply: str = ""
    suggested_reply: str = ""


class OpenUsage(CamelModel):
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    amount: float = 0
    currency: str = ""
    fallback_calls: int = 0
    missing_usage_calls: int = 0


class OpenAgentChatResponse(CamelModel):
    session_id: str
    user_id: str
    user_created: bool = False
    message_ids: list[int] = Field(default_factory=list)
    reply: str = ""
    action: str = "reply"
    segments: list[OpenSegment] = Field(default_factory=list)
    duration_ms: int = 0
    request_id: str = ""
    usage: OpenUsage = Field(default_factory=OpenUsage)
    terminal: dict[str, Any] | None = None
    enterprise_id: str | None = None


class OpenAgentRunStart(CamelModel):
    run_id: str
    session_id: str
    user_id: str
    user_created: bool = False
    status: str = "running"
    last_seq: int = 0
    enterprise_id: str | None = None


class OpenAgentRun(CamelModel):
    run_id: str
    session_id: str
    agent_id: str = ""
    role_id: str = ""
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


class OpenAgentItem(CamelModel):
    agent_id: str
    name: str = ""
    description: str = ""
    is_active: bool = True


class OpenAgentList(CamelModel):
    items: list[OpenAgentItem] = Field(default_factory=list)
    total: int = 0


class OpenRoleItem(CamelModel):
    role_id: str
    agent_id: str
    name: str = ""
    description: str = ""
    welcome_message: str = ""
    is_active: bool = True


class OpenRoleList(CamelModel):
    items: list[OpenRoleItem] = Field(default_factory=list)
    total: int = 0


class OpenSessionItem(CamelModel):
    session_id: str
    title: str = ""
    agent_id: str
    role_id: str = ""
    user_id: str
    status: str = "active"
    pinned: bool = False
    message_count: int = 0
    running_run_id: str = ""
    last_message_at: UtcDateTime | None = None
    created_at: UtcDateTime


class OpenSessionPage(CamelModel):
    items: list[OpenSessionItem] = Field(default_factory=list)
    total: int = 0
    offset: int = 0
    limit: int = 20
    has_more: bool = False


class OpenSessionDelete(CamelModel):
    deleted: bool = True
    session_id: str


class OpenSessionRenameRequest(CamelModel):
    title: str = Field(min_length=1, max_length=200, description="新的会话标题")


class OpenSessionRename(CamelModel):
    session_id: str
    title: str


class OpenSessionPinRequest(CamelModel):
    pinned: bool = Field(description="true 置顶，false 取消置顶")


class OpenSessionPin(CamelModel):
    session_id: str
    pinned: bool


class OpenSessionBatchDeleteRequest(CamelModel):
    session_ids: list[str] = Field(
        min_length=1, max_length=100, description="要删除的会话 ID 列表"
    )


class OpenSessionBatchDeleteResult(CamelModel):
    session_id: str
    deleted: bool = True


class OpenSessionBatchDelete(CamelModel):
    results: list[OpenSessionBatchDeleteResult] = Field(default_factory=list)


class OpenAttachmentItem(CamelModel):
    name: str = ""
    content_type: str = ""
    size: int = 0
    kind: str = "file"
    url: str = ""
    expires_at: str | None = None


class OpenDisplayTrace(CamelModel):
    steps: list[dict[str, Any]] = Field(default_factory=list, description="执行步骤投影，结构与 SSE step 事件一致")
    thinking: list[dict[str, Any]] = Field(
        default_factory=list, description="模型思考片段，结构与 SSE thinking 事件一致"
    )
    suppressed: bool = False
    suppressed_reason: str = ""


class OpenMessageItem(CamelModel):
    message_id: int
    role: str
    content: str = ""
    content_type: str = "text"
    terminal: dict[str, Any] | None = None
    attachments: list[OpenAttachmentItem] = Field(default_factory=list)
    display_trace: OpenDisplayTrace | None = Field(
        default=None, description="执行过程与模型思考（仅场景开启展示的首条 assistant 消息携带）"
    )
    run_status: str = Field(
        default="",
        description=(
            "该用户消息最近一轮运行的状态（running/done/error/aborted）；非用户消息为空。"
            "aborted 且其后无助手回复表示本轮被手动停止，可配合 replaceMessageId 编辑重发。"
        ),
    )
    created_at: UtcDateTime


class OpenMessagePage(CamelModel):
    items: list[OpenMessageItem] = Field(default_factory=list)
    total: int = 0
    offset: int = 0
    limit: int = 50
    has_more: bool = False


class OpenUserResolveRequest(CamelModel):
    user_id: str = Field(min_length=1, max_length=64, description="业务方用户唯一标识")


class OpenOutboxMessage(CamelModel):
    id: int = Field(description="消费消息 ID（同时是 SSE 事件游标）")
    session_id: str = Field(description="所属会话 ID")
    content: str = Field(default="", description="消息内容")
    content_type: str = Field(default="text", description="内容类型")
    case_id: str = Field(default="", description="关联人工处理单号")
    message_id: int | None = Field(default=None, description="关联的会话消息 ID")
    created_at: UtcDateTime = Field(description="创建时间（UTC）")


class OpenOutboxMessagePage(CamelModel):
    items: list[OpenOutboxMessage] = Field(default_factory=list)
    total: int = Field(default=0)
    has_more: bool = Field(default=False)


class OpenOutboxAckRequest(CamelModel):
    message_ids: list[int] = Field(
        min_length=1, max_length=200, description="已消费的消息 ID 列表"
    )


class OpenOutboxAckResponse(CamelModel):
    consumed: int = Field(default=0, description="本次实际标记为已消费的条数")


class OpenUserResolveResponse(CamelModel):
    user_id: str
    end_user_id: str
    created: bool = False
    api_key_id: str = ""


class OpenFileSignRequest(CamelModel):
    user_id: str = Field(min_length=1, max_length=64, description="业务方用户唯一标识")
    keys: list[str] = Field(
        default_factory=list,
        max_length=50,
        description="OSS 对象 key 列表（不含桶域名，允许多个）",
    )


class OpenFileSignItem(CamelModel):
    key: str
    url: str
    expires_at: str | None = None


class OpenFileSignResponse(CamelModel):
    items: list[OpenFileSignItem] = Field(default_factory=list)


class OpenError(BaseModel):
    detail: str


class OpenMemoryInfoItem(CamelModel):
    key: str
    label: str
    value: Any


class OpenMemoryProfileItem(CamelModel):
    id: str
    content: str
    created_at: UtcDateTime
    updated_at: UtcDateTime


class OpenUserMemory(CamelModel):
    user_id: str
    basic_info: list[OpenMemoryInfoItem] = Field(default_factory=list)
    profile_items: list[OpenMemoryProfileItem] = Field(default_factory=list)
    profile_text: str = ""
    updated_at: UtcDateTime


class OpenMemoryInfoDelete(CamelModel):
    deleted: bool = True
    field: str
    removed: list[str] = Field(default_factory=list)
    basic_info: list[OpenMemoryInfoItem] = Field(default_factory=list)


class OpenMemoryDelete(CamelModel):
    deleted: bool = True
    memory_id: str
    profile_text: str = ""


class OpenMemoryClear(CamelModel):
    deleted: bool = True
    user_id: str


class OpenEnterpriseIn(CamelModel):
    external_id: str = Field(default="", max_length=64, description="业务方企业 ID（可选）")
    name: str = Field(default="", max_length=120, description="企业名称；传 enterprise_id 时可省略")
    industry: str = Field(default="", max_length=120)
    scale: str = Field(default="", max_length=64)
    location: str = Field(default="", max_length=200)
    website: str = Field(default="", max_length=300)
    description: str = Field(default="", max_length=2000)


class OpenEnterpriseOut(CamelModel):
    enterprise_id: str
    external_id: str = ""
    name: str = ""
    industry: str = ""
    scale: str = ""
    location: str = ""
    website: str = ""
    description: str = ""


class OpenEnterpriseBindingOut(CamelModel):
    id: str = ""
    enterprise_id: str = ""
    enterprise_name: str = ""
    role: str = ""
    department: str = ""
    contact_info: dict[str, Any] = Field(default_factory=dict)
    is_primary: bool = False


class OpenEnterpriseInitRequest(CamelModel):
    user_id: str = Field(min_length=1, max_length=64, description="业务方 userId（联系人）")
    enterprise_id: str = Field(
        default="", max_length=36, description="选择已有企业时填写其 enterpriseId；不填则按 enterprise 新建或复用"
    )
    enterprise: OpenEnterpriseIn | None = Field(default=None, description="新建或复用企业档案")
    role: str = Field(default="", max_length=64, description="该联系人在企业中的角色/职位")
    department: str = Field(default="", max_length=64, description="该联系人在企业中的部门")
    contact_info: dict[str, Any] = Field(default_factory=dict, description="该企业下的工作联系方式")
    is_primary: bool = Field(default=False, description="多企业绑定时是否设为默认企业")


class OpenEnterpriseInitResponse(CamelModel):
    user_id: str
    enterprise: OpenEnterpriseOut
    binding: OpenEnterpriseBindingOut


class OpenEnterpriseBindingIn(CamelModel):
    user_id: str = Field(min_length=1, max_length=64, description="业务方 userId（联系人）")
    role: str = Field(default="", max_length=64)
    department: str = Field(default="", max_length=64)
    contact_info: dict[str, Any] = Field(default_factory=dict)
    is_primary: bool = False


class OpenEnterpriseBindingDelete(CamelModel):
    deleted: bool = True
    user_id: str
    enterprise_id: str


class OpenUserEnterpriseList(CamelModel):
    user_id: str
    items: list[OpenEnterpriseBindingOut] = Field(default_factory=list)


class OpenScheduledTaskItem(CamelModel):
    id: str = Field(description="定时任务 ID")
    name: str = Field(description="任务名称")
    task_type: str = Field(description="任务类型：agent（定时对话）/ inspection（巡检）")
    instruction: str = Field(default="", description="任务指令，执行时作为对话输入")
    inspection_checks: list[dict[str, Any]] = Field(
        default_factory=list, description="巡检项配置（inspection 任务专用）"
    )
    agent_id: str = Field(description="执行任务的 Agent ID")
    agent_name: str = Field(default="", description="Agent 名称")
    scenario_id: str = Field(description="执行任务的场景 ID")
    scenario_name: str = Field(default="", description="场景名称")
    creator_id: str = Field(default="", description="创建者业务用户 ID")
    repeat_type: str = Field(
        description="重复类型：interval / once / daily / weekly / monthly / yearly"
    )
    repeat_params: dict[str, Any] = Field(
        default_factory=dict, description="重复参数，如间隔、每周几、每月几号"
    )
    timezone: str = Field(description="计算执行时间使用的时区")
    valid_until: UtcDateTime | None = Field(
        default=None, description="有效期截止时间（UTC），到期后任务不再执行"
    )
    email_enabled: bool = Field(default=False, description="是否发送结果邮件")
    email_to: str = Field(default="", description="结果邮件收件人")
    status: str = Field(description="任务状态：enabled / paused / cancelled / expired")
    next_run_at: UtcDateTime | None = Field(
        default=None, description="下次计划执行时间（UTC），终态任务为 null"
    )
    last_run_at: UtcDateTime | None = Field(
        default=None, description="最近一次实际执行时间（UTC）"
    )
    unread_count: int = Field(default=0, description="该任务未读的执行结果数")
    version: int = Field(description="乐观锁版本号，修改时必须回传")
    created_at: UtcDateTime = Field(description="创建时间（UTC）")
    updated_at: UtcDateTime = Field(description="最后更新时间（UTC）")


class OpenScheduledTaskPage(CamelModel):
    items: list[OpenScheduledTaskItem] = Field(
        default_factory=list, description="当前页任务列表"
    )
    total: int = Field(default=0, description="符合过滤条件的任务总数")
    offset: int = Field(default=0, description="分页偏移量")
    limit: int = Field(default=20, description="每页条数")
    has_more: bool = Field(default=False, description="是否还有下一页")
    unread_count: int = Field(default=0, description="该用户全部未读结果数")
    by_type: dict[str, int] = Field(
        default_factory=dict, description="按任务类型的全量计数"
    )
    by_status: dict[str, int] = Field(
        default_factory=dict, description="按任务状态的全量计数"
    )


class OpenScheduledTaskPatch(CamelModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    version: int = Field(ge=1, description="当前 version，用于乐观锁；不一致返回 409")
    name: str | None = Field(
        default=None, min_length=1, max_length=120, description="新的任务名称"
    )
    instruction: str | None = Field(default=None, description="新的任务指令")
    inspection_checks: list[dict[str, Any]] | None = Field(
        default=None, description="新的巡检项配置（仅 inspection 任务）"
    )
    repeat_type: Literal["interval", "once", "daily", "weekly", "monthly", "yearly"] | None = Field(
        default=None, description="新的重复类型"
    )
    repeat_params: dict[str, Any] | None = Field(
        default=None, description="新的重复参数，需与 repeatType 匹配"
    )
    valid_until: UtcDateTime | None = Field(
        default=None, description="新的有效期截止时间（UTC），传 null 表示不设截止"
    )
    email_enabled: bool | None = Field(default=None, description="是否发送结果邮件")
    email_to: str | None = Field(
        default=None, max_length=320, description="结果邮件收件人"
    )
    status: Literal["enabled", "paused", "cancelled"] | None = Field(
        default=None,
        description="状态迁移：enabled 仅可从 paused 恢复；paused 仅可从 enabled 暂停",
    )


class OpenScheduledTaskResultItem(CamelModel):
    id: str = Field(description="执行结果 ID")
    task_id: str = Field(description="所属定时任务 ID")
    scheduled_for: UtcDateTime = Field(description="本次计划执行时间（UTC）")
    task_name: str = Field(description="任务名称快照")
    task_type: str = Field(description="任务类型：agent / inspection")
    instruction: str = Field(default="", description="任务指令快照")
    inspection_checks: list[dict[str, Any]] = Field(
        default_factory=list, description="巡检项配置快照"
    )
    agent_id: str = Field(description="执行任务的 Agent ID")
    agent_name: str = Field(default="", description="Agent 名称")
    scenario_id: str = Field(description="执行任务的场景 ID")
    scenario_name: str = Field(default="", description="场景名称")
    status: str = Field(description="执行状态：running / success / failed")
    started_at: UtcDateTime | None = Field(default=None, description="开始执行时间（UTC）")
    finished_at: UtcDateTime | None = Field(default=None, description="执行结束时间（UTC）")
    model: str | None = Field(default=None, description="本次执行使用的模型")
    trace_id: str = Field(default="", description="执行链路 traceId")
    route_trace: list[Any] = Field(default_factory=list, description="路由链路快照")
    result_text: str = Field(default="", description="结果正文")
    structured_result: Any = Field(
        default=None, description="结构化结果（巡检任务为各检查项明细）"
    )
    error: str = Field(default="", description="失败原因")
    email_status: str = Field(
        description="邮件状态：disabled / skipped / sending / sent / failed"
    )
    email_error: str = Field(default="", description="邮件发送失败原因")
    email_audit_id: int | None = Field(
        default=None, description="邮件审计记录 ID（管理端排查用）"
    )
    read_at: UtcDateTime | None = Field(default=None, description="已读时间（UTC）")
    created_at: UtcDateTime = Field(description="结果创建时间（UTC）")


class OpenScheduledTaskResultPage(CamelModel):
    items: list[OpenScheduledTaskResultItem] = Field(
        default_factory=list, description="当前页执行结果"
    )
    total: int = Field(default=0, description="符合过滤条件的总数")
    offset: int = Field(default=0, description="分页偏移量")
    limit: int = Field(default=20, description="每页条数")
    has_more: bool = Field(default=False, description="是否还有下一页")
    by_type: dict[str, int] = Field(
        default_factory=dict, description="按任务类型的全量计数"
    )
    by_status: dict[str, int] = Field(
        default_factory=dict, description="按执行状态的全量计数"
    )
    by_read: dict[str, int] = Field(
        default_factory=dict, description="按已读/未读的全量计数"
    )


class OpenScheduledTaskReadBatch(CamelModel):
    result_ids: list[str] = Field(
        min_length=1, max_length=200, description="要标记为已读的执行结果 ID 列表"
    )


class OpenScheduledTaskReadResponse(CamelModel):
    result_id: str = Field(default="", description="单条标记时的结果 ID")
    marked: int = Field(default=0, description="本次实际标记为已读的条数")
    read_at: UtcDateTime | None = Field(default=None, description="本次标记时间（UTC）")


class OpenHotUpdate(CamelModel):
    file_name: str = Field(default="", description="热更包文件名（zip）")
    size_bytes: int = Field(default=0, description="热更包字节数")
    sha256: str = Field(default="", description="热更包 SHA-256，下载后用于自校验")
    download_url: str = Field(
        default="", description="热更包固定下载地址（相对路径，302 跳转到 OSS）"
    )
    min_base_version_code: int = Field(
        default=0, description="热更包要求的最低基础安装包版本号"
    )


class OpenClientRelease(CamelModel):
    available: bool = Field(default=True, description="是否有已发布的版本")
    platform: str = Field(default="", description="平台：android / mac / win")
    arch: str = Field(default="any", description="架构：any / arm64 / x64")
    version_code: int = Field(default=0, description="整数版本号，客户端按它比较新旧")
    version_name: str = Field(default="", description="展示用版本号")
    release_notes: str = Field(default="", description="更新内容")
    file_name: str = Field(default="", description="安装包文件名")
    size_bytes: int = Field(default=0, description="安装包字节数")
    sha256: str = Field(default="", description="安装包 SHA-256，下载后用于自校验")
    download_url: str = Field(
        default="", description="固定下载地址（相对路径，302 跳转到 OSS）"
    )
    published_at: UtcDateTime | None = Field(
        default=None, description="发布时间（UTC）"
    )
    hot_update: OpenHotUpdate | None = Field(
        default=None, description="代码热更包（仅桌面端；无则需下载完整安装包）"
    )


__all__ = [
    "CamelModel",
    "OpenAgentChatRequest",
    "OpenAgentChatResponse",
    "OpenAgentItem",
    "OpenAgentList",
    "OpenAgentRun",
    "OpenAgentRunStart",
    "OpenAttachmentIn",
    "OpenAttachmentItem",
    "OpenClientRelease",
    "OpenDisplayTrace",
    "OpenFileSignItem",
    "OpenFileSignRequest",
    "OpenFileSignResponse",
    "OpenHotUpdate",
    "OpenUploadedAttachment",
    "OpenError",
    "OpenMemoryClear",
    "OpenMemoryDelete",
    "OpenMemoryInfoDelete",
    "OpenMemoryInfoItem",
    "OpenMemoryProfileItem",
    "OpenMessageItem",
    "OpenMessagePage",
    "OpenOutboxAckRequest",
    "OpenOutboxAckResponse",
    "OpenOutboxMessage",
    "OpenOutboxMessagePage",
    "OpenRoleItem",
    "OpenRoleList",
    "OpenSegment",
    "OpenSessionDelete",
    "OpenSessionItem",
    "OpenSessionPage",
    "OpenUsage",
    "OpenUserMemory",
    "OpenEnterpriseIn",
    "OpenEnterpriseOut",
    "OpenEnterpriseBindingOut",
    "OpenEnterpriseInitRequest",
    "OpenEnterpriseInitResponse",
    "OpenEnterpriseBindingIn",
    "OpenEnterpriseBindingDelete",
    "OpenUserEnterpriseList",
    "OpenUserResolveRequest",
    "OpenUserResolveResponse",
    "to_camel",
]
