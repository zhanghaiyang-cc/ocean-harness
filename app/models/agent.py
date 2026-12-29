from typing import Any

from sqlalchemy import JSON, Boolean, Float, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id


class Agent(Base, TimestampMixin):
    """Top-level assistant: model defaults plus a shared system prompt."""

    __tablename__ = "oh_agent"
    __table_args__ = {"comment": "智能体：默认模型配置与共享系统提示词"}

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="智能体 ID（UUID）"
    )
    name: Mapped[str] = mapped_column(
        String(80), unique=True, nullable=False, comment="智能体名称（唯一）"
    )
    description: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="智能体描述"
    )
    system_prompt: Mapped[str] = mapped_column(
        Text, default="", nullable=False, comment="共享系统提示词"
    )
    model: Mapped[str] = mapped_column(
        String(80), default="", nullable=False, comment="默认模型键"
    )
    temperature: Mapped[float] = mapped_column(
        Float, default=0.2, nullable=False, comment="默认采样温度"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )
    extra: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="扩展配置（JSON）"
    )


class AgentScenario(Base, TimestampMixin):
    """A routing scenario inside an agent; tools, skills and pipeline plugins bind here."""

    __tablename__ = "oh_agent_scenario"
    __table_args__ = {"comment": "智能体场景：工具、技能、流水线插件的绑定单元"}

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="场景 ID（UUID）"
    )
    agent_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_agent.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属智能体 ID",
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False, comment="场景名称")
    description: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="场景描述"
    )
    system_prompt: Mapped[str] = mapped_column(
        Text, default="", nullable=False, comment="场景系统提示词"
    )
    welcome_message: Mapped[str] = mapped_column(
        Text, default="", nullable=False, comment="欢迎语"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )
    extra: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="扩展配置（JSON）"
    )