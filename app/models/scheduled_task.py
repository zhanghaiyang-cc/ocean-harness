from datetime import datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id, utcnow


class ScheduledTaskDraft(Base, TimestampMixin):
    __tablename__ = "oh_scheduled_task_draft"
    __table_args__ = (
        Index("ix_scheduled_draft_owner", "end_user_id", "status", "expires_at"),
        {"comment": "定时任务确认草稿"},
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    end_user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    api_key_id: Mapped[str] = mapped_column(String(36), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False)
    scenario_id: Mapped[str] = mapped_column(String(36), nullable=False)
    source_session_id: Mapped[str] = mapped_column(String(36), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    consumed_task_id: Mapped[str | None] = mapped_column(String(36), nullable=True)


class ScheduledTask(Base, TimestampMixin):
    __tablename__ = "oh_scheduled_task"
    __table_args__ = (
        Index("ix_scheduled_task_due", "end_user_id", "status", "next_run_at"),
        Index("ix_scheduled_task_user_type", "end_user_id", "task_type"),
        {"comment": "终端用户定时任务"},
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    end_user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    api_key_id: Mapped[str] = mapped_column(String(36), nullable=False)
    creator_end_user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False)
    scenario_id: Mapped[str] = mapped_column(String(36), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    task_type: Mapped[str] = mapped_column(String(16), nullable=False)
    instruction: Mapped[str] = mapped_column(Text, default="", nullable=False)
    inspection_checks_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    repeat_type: Mapped[str] = mapped_column(String(16), nullable=False)
    repeat_params_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai", nullable=False)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    email_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    email_to: Mapped[str] = mapped_column(String(320), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="enabled", nullable=False)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)


class ScheduledTaskResult(Base):
    __tablename__ = "oh_scheduled_task_result"
    __table_args__ = (
        UniqueConstraint("task_id", "scheduled_for", name="uq_scheduled_result_schedule"),
        Index("ix_scheduled_result_user_task", "end_user_id", "task_id", "created_at"),
        Index("ix_scheduled_result_user_read", "end_user_id", "read_at"),
        {"comment": "定时任务执行结果"},
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False)
    end_user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    task_name: Mapped[str] = mapped_column(String(120), nullable=False)
    task_type: Mapped[str] = mapped_column(String(16), nullable=False)
    instruction: Mapped[str] = mapped_column(Text, default="", nullable=False)
    inspection_checks_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False)
    agent_name: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    scenario_id: Mapped[str] = mapped_column(String(36), nullable=False)
    scenario_name: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    trace_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    route_trace_json: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    result_text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    structured_result_json: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    email_status: Mapped[str] = mapped_column(String(16), default="disabled", nullable=False)
    email_error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    email_audit_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class ScheduledTaskEvent(Base):
    __tablename__ = "oh_scheduled_task_event"
    __table_args__ = (
        Index("ix_scheduled_event_user_id", "end_user_id", "id"),
        Index("ix_scheduled_event_result", "result_id"),
        {"comment": "定时任务结果 SSE 事件"},
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    end_user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False)
    result_id: Mapped[str] = mapped_column(String(36), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
