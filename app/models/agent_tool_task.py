from datetime import datetime

from sqlalchemy import DateTime, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow


class AgentToolTask(Base):
    __tablename__ = "oh_agent_tool_task"
    __table_args__ = (
        Index("ix_agent_tool_task_task_id", "task_id", unique=True),
        {"comment": "场景 MCP 工具异步任务消费台账"},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(32), nullable=False)
    scenario_id: Mapped[str] = mapped_column(String(36), default="", nullable=False)
    consumer_user_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expire_announced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)