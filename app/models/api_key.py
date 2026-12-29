from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id


class ApiKey(Base, TimestampMixin):
    __tablename__ = "oh_api_key"
    __table_args__ = (
        Index("ix_api_key_active", "is_active", "created_at"),
        {"comment": "对外 API Key"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="API Key ID（UUID）"
    )
    name: Mapped[str] = mapped_column(String(80), default="", nullable=False, comment="名称")
    key_prefix: Mapped[str] = mapped_column(
        String(24), default="", nullable=False, comment="明文前缀（仅展示）"
    )
    key_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True, comment="SHA-256 哈希"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="吊销时间"
    )
    allowed_operations: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="允许的 operationId 列表"
    )
    allowed_agent_ids: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="允许的 Agent ID 列表"
    )
    allowed_scenario_ids: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="允许的场景 ID 列表"
    )
    allowed_provider_keys: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="允许转发的模型 provider_key 列表"
    )
    allowed_mcp_tool_ids: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="允许工作台和对外 MCP 调用的工具 ID 列表"
    )
    allowed_skill_ids: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="允许工作台下载的技能 ID 列表"
    )
    allowed_knowledge_base_ids: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="允许工作台启用的知识库 ID 列表"
    )
    allowed_a2a_scenario_ids: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="允许作为 A2A Agent 调用的场景 ID 列表"
    )
    agent_daily_token_limit: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="Agent 对话每日 token 限额（0 表示不限）"
    )
    relay_daily_token_limit: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="模型转发每日 token 限额（0 表示不限）"
    )
    can_control_reasoning: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        comment="是否允许调用时覆盖 Agent 思考强度",
    )
    workstation_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        comment="是否允许该 Key 用于 Ocean Harness 工作站（本地客户端）",
    )
    is_system_default: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        comment="是否为 App/工作台系统专用默认 Key",
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="最近使用时间"
    )
    created_by: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="创建人（管理员 ID）"
    )