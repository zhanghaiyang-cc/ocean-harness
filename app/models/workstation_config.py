"""Workstation user config snapshot: one row per terminal user.

Keeps the non-secret workstation configuration (plugin favorites, schedule
definitions, market skills, enabled MCP tools, enabled knowledge bases) as a
single JSON blob so a reinstall or a new machine can restore it. Rows are keyed
by ``user_id`` (the account's ``oh_end_user.id``): a reinstall creates a new
device key but keeps the same account user.
"""

from sqlalchemy import JSON, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id


class WorkstationConfig(Base, TimestampMixin):
    __tablename__ = "oh_workstation_config"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_workstation_config_user"),
        {"comment": "工作台用户配置快照（单用户单行 JSON 分区）"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="主键 ID"
    )
    user_id: Mapped[str] = mapped_column(
        String(36), nullable=False, comment="终端用户 ID（oh_end_user.id）"
    )
    api_key_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="最近一次写入所用 API Key ID"
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, default=1, nullable=False, comment="快照结构版本"
    )
    revision: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="配置版本号，每次写入自增（乐观锁）"
    )
    config: Mapped[dict] = mapped_column(
        JSON, nullable=False, comment="配置快照 JSON（按分区存放）"
    )
    device_id: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="最近上报设备 ID"
    )
    device_name: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="最近上报设备名"
    )
    client_version: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="最近上报客户端版本"
    )
