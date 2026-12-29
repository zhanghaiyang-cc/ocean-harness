from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id


class App(Base, TimestampMixin):
    """Application bundle: planner rules plus a declared set of MCP tools.

    Rules are advisory guidance for the planner only; installing an app on a
    scenario materializes its tool_ids into oh_scenario_tool.
    """

    __tablename__ = "oh_app"
    __table_args__ = {"comment": "应用：面向 App 场景的编排规则与工具集合"}

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="应用 ID（UUID）"
    )
    name: Mapped[str] = mapped_column(
        String(80), unique=True, nullable=False, comment="应用名称（唯一）"
    )
    description: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="应用描述"
    )
    planner_rules: Mapped[str] = mapped_column(
        Text, default="", nullable=False, comment="注入计划器的编排规则（≤4KB）"
    )
    tool_ids: Mapped[list[str]] = mapped_column(
        JSON, default=list, nullable=False, comment="声明的工具 ID 列表"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )
    sort: Mapped[int] = mapped_column(default=0, nullable=False, comment="排序值")

    def tool_ids_list(self) -> list[str]:
        raw: Any = self.tool_ids
        if not isinstance(raw, list):
            return []
        return [str(item) for item in raw if str(item).strip()]


class ScenarioApp(Base, TimestampMixin):
    """Binding between a scenario and an installed application."""

    __tablename__ = "oh_scenario_app"
    __table_args__ = (
        UniqueConstraint("scenario_id", "app_id", name="uq_scenario_app"),
        {"comment": "场景安装的应用"},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="主键 ID")
    scenario_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_agent_scenario.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="场景 ID",
    )
    app_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_app.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="应用 ID",
    )
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )
    sort: Mapped[int] = mapped_column(default=0, nullable=False, comment="排序值")
