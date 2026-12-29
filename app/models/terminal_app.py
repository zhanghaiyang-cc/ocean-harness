from sqlalchemy import JSON, Boolean, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id


class TerminalApp(Base, TimestampMixin):
    __tablename__ = "oh_terminal_app"
    __table_args__ = {"comment": "终端应用：可分发安装包的应用"}

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="应用 ID（UUID）"
    )
    name: Mapped[str] = mapped_column(
        String(128), unique=True, nullable=False, comment="应用名（唯一）"
    )
    slug: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, comment="应用唯一标识，用于下载 URL，创建后固定"
    )
    description: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="简介"
    )
    long_description: Mapped[str] = mapped_column(
        Text, default="", nullable=False, comment="长描述 / 应用介绍"
    )
    icon_url: Mapped[str] = mapped_column(
        String(512), default="", nullable=False, comment="外链图标 URL"
    )
    icon_oss_key: Mapped[str] = mapped_column(
        String(512), default="", nullable=False, comment="上传图标 OSS 对象 key"
    )
    package_name: Mapped[str] = mapped_column(
        String(255), default="", nullable=False, comment="包名 / bundle id"
    )
    version_source_notes: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="版本号来源说明"
    )
    supported_platforms: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=True,
        comment="支持的操作系统列表：android / mac / win；为空表示不支持任何系统",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用（false 为已下架）"
    )
    created_by: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="创建人（管理员 ID）"
    )
