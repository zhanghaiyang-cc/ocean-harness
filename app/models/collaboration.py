"""Workstation collaboration: devices, commands, events, artifacts, presence.

All rows are scoped by (api_key_id, user_id): one API key may map to many
terminal users, so user_id filtering is a security boundary, not a convenience.
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, new_id, utcnow


class CollabDevice(Base):
    __tablename__ = "oh_collab_device"
    __table_args__ = (
        UniqueConstraint("user_id", "device_id", name="uq_collab_device_user_device"),
        {"comment": "协作工作站设备：注册信息与 App 操作权限开关"},
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    api_key_id: Mapped[str] = mapped_column(String(36), nullable=False, comment="API Key ID")
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, comment="终端用户内部 ID")
    device_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="客户端生成的设备 ID")
    name: Mapped[str] = mapped_column(String(128), default="", nullable=False, comment="设备名")
    collab_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="协作总开关"
    )
    allow_create_session: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="允许 App 新建会话"
    )
    allow_delete_session: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="允许 App 删除会话"
    )
    allow_send_task: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="允许 App 发送新任务/消息"
    )
    state_json: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="最近一次工作区/会话快照"
    )
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class CollabCommand(Base):
    __tablename__ = "oh_collab_command"
    __table_args__ = (
        Index("ix_collab_command_device_status_id", "device_id", "status", "id"),
        {"comment": "App 下发给工作站的指令留痕（审计）"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    api_key_id: Mapped[str] = mapped_column(String(36), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    device_id: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="list_state / session_history / create_session / send_message / delete_session / rename_session / pin_session / archive_session / mark_read / list_models / artifact_request",
    )
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        default="pending",
        nullable=False,
        comment="pending / dispatched / done / failed / expired",
    )
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CollabEvent(Base):
    __tablename__ = "oh_collab_event"
    __table_args__ = (
        Index("ix_collab_event_user_device_id", "user_id", "device_id", "id"),
        {"comment": "协作事件流：执行摘要/状态/产物/指令结果，自增 ID 即 SSE 游标"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    api_key_id: Mapped[str] = mapped_column(String(36), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    device_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    kind: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        comment="summary / status / artifact / command_result",
    )
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class CollabArtifact(Base):
    __tablename__ = "oh_collab_artifact"
    __table_args__ = (
        UniqueConstraint(
            "device_id", "task_id", "path_hash", "kind", name="uq_collab_artifact_path_kind"
        ),
        {"comment": "任务产物：按需上传 OSS 的登记与状态"},
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    api_key_id: Mapped[str] = mapped_column(String(36), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    device_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    path: Mapped[str] = mapped_column(String(1024), nullable=False, comment="工作站内文件路径")
    # MySQL utf8mb4 索引上限 3072 字节，path(1024) 直接入唯一键会超限，用 sha256 定长列代替。
    path_hash: Mapped[str] = mapped_column(String(64), nullable=False, comment="path 的 sha256")
    name: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    mime: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    kind: Mapped[str] = mapped_column(
        String(16), default="original", nullable=False, comment="original / thumbnail"
    )
    oss_key: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        default="requested",
        nullable=False,
        comment="requested / ready / failed",
    )
    error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class CollabPresence(Base):
    __tablename__ = "oh_collab_presence"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "kind", "device_id", name="uq_collab_presence_user_kind_device"
        ),
        {"comment": "在线状态：工作站 WS 心跳 / App 轻量心跳"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    api_key_id: Mapped[str] = mapped_column(String(36), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, comment="workstation / app")
    device_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    name: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False
    )