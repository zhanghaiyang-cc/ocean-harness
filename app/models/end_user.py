from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id, utcnow


class EndUser(Base, TimestampMixin):
    __tablename__ = "oh_end_user"
    __table_args__ = (
        UniqueConstraint("api_key_id", "external_ref", name="uq_end_user_external_ref"),
        Index("ix_end_user_external_ref", "external_ref"),
        {"comment": "会话用户（终端用户）"},
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: "u_" + uuid4().hex,
        comment="用户 ID：内部 u_ + 32hex / 外部 x_ + 32hex",
    )
    external_ref: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="业务方 user_id 原文（内部用户为空）"
    )
    api_key_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="映射作用域 API Key（内部用户为空）"
    )
    basic_info: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="基本信息（JSON）"
    )
    profile: Mapped[str] = mapped_column(
        String(2048), default="", nullable=False, comment="用户画像"
    )
    workstation_profile: Mapped[str] = mapped_column(
        String(2048), default="", nullable=False, comment="工作台记忆快照"
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="逻辑删除时间（账号注销后保留墓碑）"
    )


class Enterprise(Base, TimestampMixin):
    __tablename__ = "oh_enterprise"
    __table_args__ = (
        UniqueConstraint("api_key_id", "external_ref", name="uq_enterprise_external_ref"),
        Index("ix_enterprise_api_key_name", "api_key_id", "name"),
        {"comment": "企业客户（组织）"},
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: "ent_" + uuid4().hex,
        comment="企业 ID：ent_ + 32hex",
    )
    api_key_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="租户作用域 API Key（内部为空）"
    )
    external_ref: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="业务方企业 ID 原文"
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False, comment="企业名称")
    industry: Mapped[str] = mapped_column(String(120), default="", nullable=False, comment="行业")
    scale: Mapped[str] = mapped_column(String(64), default="", nullable=False, comment="规模")
    location: Mapped[str] = mapped_column(String(200), default="", nullable=False, comment="所在地")
    website: Mapped[str] = mapped_column(String(300), default="", nullable=False, comment="官网")
    description: Mapped[str] = mapped_column(String(2000), default="", nullable=False, comment="简介")
    extra: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="扩展信息（JSON）"
    )


class EndUserEnterprise(Base, TimestampMixin):
    __tablename__ = "oh_end_user_enterprise"
    __table_args__ = (
        UniqueConstraint("user_id", "enterprise_id", name="uq_end_user_enterprise"),
        Index("ix_end_user_enterprise_enterprise", "enterprise_id"),
        Index("ix_end_user_enterprise_user", "user_id"),
        {"comment": "联系人与企业客户的绑定关系（含该企业内的角色）"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="绑定 ID"
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_end_user.id", ondelete="CASCADE"),
        nullable=False,
        comment="联系人（终端用户）ID",
    )
    enterprise_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_enterprise.id", ondelete="CASCADE"),
        nullable=False,
        comment="企业 ID",
    )
    role: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="该企业内的角色/职位（自由文本）"
    )
    department: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="该企业内的部门"
    )
    contact_info: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="该企业下的工作联系方式等（JSON）"
    )
    is_primary: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="多绑定时是否默认企业"
    )
    source: Mapped[str] = mapped_column(
        String(32), default="", nullable=False, comment="绑定来源：scenario_default/init_api/admin"
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="逻辑删除时间"
    )


class EndUserAgent(Base):
    __tablename__ = "oh_end_user_agent"
    __table_args__ = (
        UniqueConstraint("user_id", "agent_id", name="uq_end_user_agent"),
        Index("ix_end_user_agent_agent", "agent_id"),
        {"comment": "终端用户使用过的 Agent"},
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键 ID"
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_end_user.id", ondelete="CASCADE"),
        nullable=False,
        comment="用户 ID",
    )
    agent_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_agent.id", ondelete="CASCADE"),
        nullable=False,
        comment="Agent ID",
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="首次使用时间"
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="最近使用时间"
    )


class EndUserMemory(Base, TimestampMixin):
    __tablename__ = "oh_end_user_memory"
    __table_args__ = (
        Index("ix_user_memory_user_status", "user_id", "status", "sort_order"),
        Index("ix_user_memory_scope_status", "user_id", "scope", "status", "sort_order"),
        {"comment": "终端用户画像约束条目"},
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("oh_end_user.id", ondelete="CASCADE"), nullable=False
    )
    # app = App 端画像；workstation = 工作台记忆。两端共用一张表但互不串行。
    scope: Mapped[str] = mapped_column(
        String(16), default="app", nullable=False, index=True, comment="记忆作用域"
    )
    manual: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否用户手动维护"
    )
    content: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    category: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    merged_into_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    source_agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    source_scenario_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    source_session_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    source_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    seen_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)


class EndUserMemoryExtraction(Base, TimestampMixin):
    __tablename__ = "oh_end_user_memory_extraction"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "scope",
            "session_id",
            "user_message_id",
            name="uq_memory_extraction_turn",
        ),
        Index("ix_memory_extraction_status", "status"),
        Index("ix_memory_extraction_user_session", "user_id", "session_id"),
        {"comment": "用户记忆抽取台账"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("oh_end_user.id", ondelete="CASCADE"), nullable=False
    )
    scope: Mapped[str] = mapped_column(
        String(16), default="app", nullable=False, index=True, comment="记忆作用域"
    )
    manual: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否人工操作台账"
    )
    session_id: Mapped[str] = mapped_column(String(36), nullable=False)
    user_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    ops_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str] = mapped_column(String(500), default="", nullable=False)