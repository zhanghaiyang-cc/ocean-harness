from sqlalchemy import Boolean, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class ScenarioTool(Base, TimestampMixin):
    """Binding between a scenario and a registry tool.

    ``slot`` is empty for ordinary business tools. Pipeline plugins carry their
    plugin type (gatekeeper / reply_finalizer) as the slot; a scenario may bind
    at most one handler per slot.
    """

    __tablename__ = "oh_scenario_tool"
    __table_args__ = (
        UniqueConstraint("scenario_id", "tool_id", name="uq_scenario_tool"),
        Index("ix_scenario_tool_slot", "scenario_id", "slot"),
        {"comment": "场景与注册工具的绑定关系"},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="主键 ID")
    scenario_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_agent_scenario.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="场景 ID",
    )
    tool_id: Mapped[str] = mapped_column(String(80), nullable=False, comment="工具 ID")
    stage: Mapped[str] = mapped_column(
        String(20), default="execute", nullable=False, comment="执行阶段"
    )
    slot: Mapped[str] = mapped_column(
        String(30), default="", nullable=False, comment="插件槽位，普通工具为空"
    )
    sort: Mapped[int] = mapped_column(default=0, nullable=False, comment="排序值")
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )
    app_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="归属应用 ID，空表示手动绑定"
    )
    claimed_from_manual: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        comment="安装应用时是否接管了原本手动绑定的行",
    )