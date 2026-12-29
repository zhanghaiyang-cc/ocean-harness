from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id


class McpGroup(Base, TimestampMixin):
    __tablename__ = "oh_mcp_group"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    tool_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)


class McpServer(Base, TimestampMixin):
    """An external MCP server reached over Streamable HTTP or legacy SSE.

    ``tool_slug`` is a stable short token baked into every tool id derived from
    this server, so re-discovering tools never rewrites scenario bindings.
    """

    __tablename__ = "oh_mcp_server"
    __table_args__ = {"comment": "外部 MCP 服务：远程 Streamable HTTP / SSE 端点"}

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id, comment="服务 ID")
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, comment="服务名称（唯一）")
    display_name: Mapped[str] = mapped_column(
        String(80), default="", nullable=False, comment="备注名（仅展示，留空用服务名）"
    )
    tool_slug: Mapped[str] = mapped_column(
        String(8), unique=True, nullable=False, comment="工具标识前缀片段（稳定，不随改名变化）"
    )
    description: Mapped[str] = mapped_column(String(500), default="", nullable=False, comment="描述")
    base_url: Mapped[str] = mapped_column(String(512), nullable=False, comment="MCP 端点地址")
    transport: Mapped[str] = mapped_column(
        String(16), default="streamable_http", nullable=False, comment="传输协议：streamable_http/sse"
    )
    headers_cipher: Mapped[str] = mapped_column(Text, default="", nullable=False, comment="加密后的自定义请求头 JSON")
    headers_hint: Mapped[str] = mapped_column(
        String(200), default="", nullable=False, comment="请求头掩码提示（不含明文）"
    )
    auth_type: Mapped[str] = mapped_column(
        String(16), default="", nullable=False, comment="认证方式：空=静态头/无，oauth=MCP OAuth"
    )
    oauth_client_id: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="OAuth 动态注册得到的 client_id"
    )
    oauth_state_hash: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="进行中授权 state 的 sha256（单次消费）"
    )
    oauth_pending_cipher: Mapped[str] = mapped_column(
        Text, default="", nullable=False, comment="加密后的进行中授权参数 JSON"
    )
    oauth_token_cipher: Mapped[str] = mapped_column(
        Text, default="", nullable=False, comment="加密后的 OAuth token JSON"
    )
    tool_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="最近一次探测到的工具数")
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近同步时间")
    last_error: Mapped[str] = mapped_column(String(500), default="", nullable=False, comment="最近同步/调用失败原因")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, comment="是否启用")


class McpServerTool(Base, TimestampMixin):
    """One tool advertised by an external server, kept so bindings stay stable."""

    __tablename__ = "oh_mcp_server_tool"
    __table_args__ = (
        UniqueConstraint("server_id", "remote_name", name="uq_mcp_server_tool"),
        {"comment": "外部 MCP 服务工具：探测结果与启用开关"},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="主键 ID")
    server_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_mcp_server.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="所属外部服务 ID",
    )
    remote_name: Mapped[str] = mapped_column(String(128), nullable=False, comment="远端原始工具名")
    tool_id: Mapped[str] = mapped_column(String(96), unique=True, nullable=False, comment="平台内工具 ID")
    title: Mapped[str] = mapped_column(String(128), default="", nullable=False, comment="展示名称")
    description: Mapped[str] = mapped_column(Text, default="", nullable=False, comment="远端工具说明")
    input_schema: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True, comment="入参 JSON Schema")
    annotations: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="远端工具注解（readOnlyHint 等）"
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, comment="是否放入场景候选池")
    parallel_safe: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否允许执行器并行调用"
    )
    stale: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, comment="远端已不再提供该工具")
