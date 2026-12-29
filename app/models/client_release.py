from sqlalchemy import (
    BigInteger,
    Boolean,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id


class ClientRelease(Base, TimestampMixin):
    __tablename__ = "oh_client_release"
    __table_args__ = (
        UniqueConstraint(
            "app_id", "platform", "arch", "version_code", name="uq_client_release_ver"
        ),
        Index(
            "ix_client_release_lookup", "app_id", "platform", "arch", "version_code"
        ),
        {"comment": "客户端（App / 工作站）版本发布记录"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="版本记录 ID（UUID）"
    )
    app_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="所属终端应用 ID"
    )
    platform: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="平台：android / mac / win"
    )
    arch: Mapped[str] = mapped_column(
        String(16), default="", nullable=False, comment="架构：arm64 / x64；空串表示通用包"
    )
    version_code: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="整数版本号，唯一比较依据"
    )
    version_name: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="展示用版本号，如 1.3.2"
    )
    release_notes: Mapped[str] = mapped_column(
        Text, default="", nullable=False, comment="更新内容"
    )
    file_name: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="安装包原始文件名"
    )
    file_ext: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="安装包扩展名：apk / dmg / exe"
    )
    size_bytes: Mapped[int] = mapped_column(
        BigInteger, nullable=False, comment="安装包字节数"
    )
    sha256: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="安装包 SHA-256"
    )
    oss_key: Mapped[str] = mapped_column(
        String(512), nullable=False, comment="OSS 对象 key"
    )
    content_type: Mapped[str] = mapped_column(
        String(128), nullable=False, comment="安装包 MIME"
    )
    is_published: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否已上架（下架后不计入最新版本）"
    )
    uploaded_by: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="发布人（管理员 ID）"
    )
    hot_file_name: Mapped[str] = mapped_column(
        String(255), default="", nullable=False, comment="热更包文件名（zip）"
    )
    hot_size_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="热更包字节数"
    )
    hot_sha256: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="热更包 SHA-256"
    )
    hot_oss_key: Mapped[str] = mapped_column(
        String(512), default="", nullable=False, comment="热更包 OSS 对象 key"
    )
    hot_min_base_version_code: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="热更包要求的最低基础安装包版本号"
    )
