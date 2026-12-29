from sqlalchemy import ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class AdminUserPermission(Base):
    __tablename__ = "oh_admin_user_permission"
    __table_args__ = (
        UniqueConstraint("user_id", "permission_key", name="uq_admin_user_permission"),
        {"comment": "管理员权限点"},
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键 ID"
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("oh_admin_user.id", ondelete="CASCADE"),
        nullable=False,
        comment="管理员 ID",
    )
    permission_key: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="权限点 key"
    )


class AdminAgentScope(Base):
    __tablename__ = "oh_admin_agent_scope"
    __table_args__ = (
        UniqueConstraint("user_id", "agent_id", name="uq_admin_agent_scope"),
        Index("ix_admin_agent_scope_agent", "agent_id"),
        {"comment": "管理员可访问 Agent 范围"},
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键 ID"
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("oh_admin_user.id", ondelete="CASCADE"),
        nullable=False,
        comment="管理员 ID",
    )
    agent_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_agent.id", ondelete="CASCADE"),
        nullable=False,
        comment="Agent ID",
    )