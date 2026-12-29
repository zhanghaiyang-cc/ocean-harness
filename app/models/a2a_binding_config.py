from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class A2aBindingConfig(Base, TimestampMixin):
    __tablename__ = "oh_a2a_binding_config"
    __table_args__ = (
        UniqueConstraint("scenario_id", "tool_id", name="uq_a2a_binding_config"),
        {"comment": "A2A 绑定的调用方默认配置"},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    scenario_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("oh_agent_scenario.id", ondelete="CASCADE"), nullable=False
    )
    tool_id: Mapped[str] = mapped_column(String(80), nullable=False)
    default_reasoning_level: Mapped[str] = mapped_column(
        String(16), default="", nullable=False
    )
