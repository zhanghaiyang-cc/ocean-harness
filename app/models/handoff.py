from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, new_id, utcnow


class HandoffCase(Base):
    __tablename__ = "oh_handoff_case"
    __table_args__ = (
        UniqueConstraint(
            "scenario_id", "session_id", "user_message_id", name="uq_handoff_case_msg"
        ),
        Index("ix_handoff_case_status_created", "status", "created_at"),
        {"comment": "人工处理单：拒答/转人工终止记录"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="主键 ID"
    )
    case_public_id: Mapped[str] = mapped_column(
        String(32), unique=True, nullable=False, comment="对外单号（hc_ 前缀拼接）"
    )
    scenario_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="场景 ID"
    )
    agent_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="智能体 ID"
    )
    session_id: Mapped[str] = mapped_column(
        String(36), nullable=False, comment="会话 ID"
    )
    user_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="终端用户 ID"
    )
    api_key_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="API Key ID"
    )
    user_message_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="对应的用户消息 ID（幂等键）"
    )
    assistant_message_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="终止消息 ID"
    )
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="终止类型：refuse / handoff"
    )
    code: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="终止原因码（闭集）"
    )
    reason: Mapped[str] = mapped_column(
        Text, default="", nullable=False, comment="终止原因"
    )
    suggested_reply: Mapped[str] = mapped_column(
        Text, default="", nullable=False, comment="建议回复（仅人工可见）"
    )
    suggested_actions: Mapped[list[Any] | None] = mapped_column(
        JSON, nullable=True, comment="建议操作列表（仅人工可见）"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        default="pending_human",
        nullable=False,
        comment="状态：pending_human / in_progress / completed / closed",
    )
    assignee: Mapped[str] = mapped_column(
        String(80), default="", nullable=False, comment="受理人"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MessageOutbox(Base):
    __tablename__ = "oh_message_outbox"
    __table_args__ = (
        Index("ix_message_outbox_session_status_id", "session_id", "status", "id"),
        Index("ix_message_outbox_case", "handoff_case_id"),
        {"comment": "消息消费表：后台主动发给终端用户的消息，待终端消费"},
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="自增 ID（消费游标）"
    )
    session_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_session.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属会话 ID",
    )
    scenario_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="场景 ID"
    )
    agent_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="智能体 ID"
    )
    user_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="终端用户 ID"
    )
    api_key_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="API Key ID"
    )
    handoff_case_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="关联人工处理单内部 ID"
    )
    handoff_case_public_id: Mapped[str] = mapped_column(
        String(32), default="", nullable=False, comment="关联人工处理单对外单号"
    )
    message_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="关联的会话消息 ID"
    )
    content: Mapped[str] = mapped_column(Text, default="", nullable=False, comment="消息内容")
    content_type: Mapped[str] = mapped_column(
        String(20), default="text", nullable=False, comment="内容类型（text）"
    )
    status: Mapped[str] = mapped_column(
        String(16),
        default="pending",
        nullable=False,
        comment="消费状态：pending / completed / cancelled",
    )
    operator_id: Mapped[str] = mapped_column(
        String(80), default="", nullable=False, comment="发送操作人 ID"
    )
    operator_name: Mapped[str] = mapped_column(
        String(80), default="", nullable=False, comment="发送操作人名称"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="创建时间"
    )
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="完成消费时间"
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="取消关闭时间"
    )
