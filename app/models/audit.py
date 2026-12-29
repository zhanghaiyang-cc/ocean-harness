from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow
from app.models.usage import BigIntPK


class AdminLoginLog(Base):
    __tablename__ = "oh_admin_login_log"
    __table_args__ = (
        Index("ix_loginlog_created", "created_at"),
        Index("ix_loginlog_user_created", "username", "created_at"),
        {"comment": "管理员登录尝试审计"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="尝试登录的用户名"
    )
    user_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="解析到的管理员 ID（失败可空）"
    )
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, comment="是否成功")
    reason: Mapped[str] = mapped_column(
        String(64),
        default="",
        nullable=False,
        comment="失败原因：bad_credentials/inactive/ok",
    )
    ip: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="客户端 IP"
    )
    user_agent: Mapped[str] = mapped_column(
        String(256), default="", nullable=False, comment="UA 截断 256"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False
    )


class AdminRequestLog(Base):
    __tablename__ = "oh_admin_request_log"
    __table_args__ = (
        Index("ix_reqlog_created", "created_at"),
        Index("ix_reqlog_actor_created", "actor", "created_at"),
        Index("ix_reqlog_route_created", "method", "route", "created_at"),
        {"comment": "管理端写操作请求审计"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(
        String(80),
        default="",
        nullable=False,
        comment="admin:1 / mcp:shared-key / anonymous",
    )
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    route: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        comment="路由模板 scope['route'].path_format；未匹配时为原始 path",
    )
    path: Mapped[str] = mapped_column(
        String(300), default="", nullable=False, comment="原始 path（去 query）"
    )
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ip: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    user_agent: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    error: Mapped[str] = mapped_column(
        String(256),
        default="",
        nullable=False,
        comment="预留字段；v1 一律留空（中间件取不到响应体 detail）",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False
    )


class AdminAuditLog(Base):
    __tablename__ = "oh_admin_audit_log"
    __table_args__ = (
        Index("ix_audit_created", "created_at"),
        Index("ix_audit_resource", "resource_type", "resource_id", "created_at"),
        Index("ix_audit_actor_created", "actor", "created_at"),
        {"comment": "数据变更审计（update/delete 的字段级快照）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(
        String(80), default="", nullable=False, comment="操作人标识"
    )
    action: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="update / delete / bulk_delete"
    )
    resource_type: Mapped[str] = mapped_column(
        String(80), nullable=False, comment="ORM 类名或逻辑表名"
    )
    resource_id: Mapped[str] = mapped_column(
        String(64), default="", nullable=False
    )
    label: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="人类可读名，如 Agent 名"
    )
    changes: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="{'field': {'old':..,'new':..}}"
    )
    source: Mapped[str] = mapped_column(
        String(20),
        default="api",
        nullable=False,
        comment="api/mcp/bulk",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False
    )
