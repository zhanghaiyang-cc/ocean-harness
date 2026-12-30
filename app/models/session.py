from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id


class ChatSession(Base, TimestampMixin):
    __tablename__ = "oh_session"
    __table_args__ = (
        Index("ix_session_scope", "agent_id", "scenario_id", "last_message_at"),
        Index("ix_session_user", "user_id", "last_message_at"),
        Index("ix_session_api_key", "api_key_id", "last_message_at"),
        {"comment": "聊天会话"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="会话 ID（UUID）"
    )
    agent_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_agent.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="所属智能体 ID",
    )
    scenario_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("oh_agent_scenario.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属场景 ID",
    )
    user_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="所属用户 ID"
    )
    enterprise_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="当前对话对面企业 ID（个人会话为空）"
    )
    api_key_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="所属 API Key ID（对外调用）"
    )
    external_user_id: Mapped[str] = mapped_column(
        String(80), default="", nullable=False, comment="外部用户标识"
    )
    title: Mapped[str] = mapped_column(String(200), default="", nullable=False, comment="会话标题")
    status: Mapped[str] = mapped_column(
        String(20), default="active", nullable=False, comment="会话状态（active 等）"
    )
    pinned: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否置顶"
    )
    extra: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="扩展信息（JSON）"
    )
    state_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="结构化任务状态（会话级，v1）"
    )
    last_message_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="最近消息时间"
    )


class Message(Base):
    __tablename__ = "oh_message"
    __table_args__ = (
        Index("ix_message_session", "session_id", "id"),
        {"comment": "会话消息"},
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键 ID"
    )
    session_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_session.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属会话 ID",
    )
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="消息角色（user/assistant/tool）"
    )
    content: Mapped[str] = mapped_column(Text, default="", nullable=False, comment="消息内容")
    content_type: Mapped[str] = mapped_column(
        String(20), default="text", nullable=False, comment="内容类型（text/json 等）"
    )
    tool_name: Mapped[str] = mapped_column(
        String(80), default="", nullable=False, comment="工具名（工具类消息）"
    )
    trace: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="链路追踪信息（JSON）"
    )
    attachments: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON,
        nullable=True,
        comment="附件元数据 [{key,name,size,content_type,kind}]，不含 URL",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.utcnow(), nullable=False, comment="创建时间"
    )


class PipelineRun(Base):
    __tablename__ = "oh_pipeline_run"
    __table_args__ = (
        Index("ix_pipeline_run_session", "session_id", "id"),
        {"comment": "流水线执行记录"},
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键 ID"
    )
    public_id: Mapped[str] = mapped_column(
        String(32),
        unique=True,
        nullable=False,
        default=lambda: uuid4().hex,
        comment="对外 run ID",
    )
    session_id: Mapped[str] = mapped_column(String(36), nullable=False, comment="会话 ID")
    message_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="关联消息 ID"
    )
    user_message_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="关联用户消息 ID"
    )
    scenario_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="场景 ID"
    )
    pipeline: Mapped[str] = mapped_column(String(60), default="", nullable=False, comment="流水线名称")
    action: Mapped[str] = mapped_column(
        String(30), default="", nullable=False, comment="最终动作"
    )
    status: Mapped[str] = mapped_column(
        String(16),
        default="done",
        server_default="done",
        nullable=False,
        comment="执行状态（running/done/error/aborted）",
    )
    error: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="失败信息"
    )
    request_id: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="请求 ID"
    )
    duration_ms: Mapped[int] = mapped_column(default=0, nullable=False, comment="耗时（毫秒）")
    trace_id: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="Langfuse trace ID"
    )
    route_trace: Mapped[list[Any] | None] = mapped_column(
        JSON, nullable=True, comment="路由轨迹（JSON 数组）"
    )
    terminal: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="终止信息（拒答/转人工）"
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="开始时间"
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="结束时间"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.utcnow(), nullable=False, comment="创建时间"
    )


class ChatRunEvent(Base):
    __tablename__ = "oh_chat_run_event"
    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uq_run_event_seq"),
        Index("ix_run_event_run_seq", "run_id", "seq"),
        {"comment": "对话运行事件"},
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键 ID"
    )
    run_id: Mapped[int] = mapped_column(
        Integer, nullable=False, index=True, comment="运行 ID（oh_pipeline_run.id）"
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False, comment="运行内事件序号")
    event: Mapped[str] = mapped_column(String(32), nullable=False, comment="事件名")
    data: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="事件数据（JSON）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.utcnow(), nullable=False, comment="创建时间"
    )


class PipelineCheckpoint(Base):
    __tablename__ = "oh_pipeline_checkpoint"
    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uq_pipeline_checkpoint_seq"),
        Index("ix_pipeline_checkpoint_run_seq", "run_id", "seq"),
        {"comment": "流水线执行状态快照"},
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键 ID"
    )
    run_id: Mapped[int] = mapped_column(
        Integer, nullable=False, index=True, comment="运行 ID（oh_pipeline_run.id）"
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False, comment="运行内快照序号")
    kind: Mapped[str] = mapped_column(String(32), nullable=False, comment="快照边界类型")
    state_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, comment="执行状态快照（JSON）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.utcnow(), nullable=False, comment="创建时间"
    )