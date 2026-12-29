from sqlalchemy import Boolean, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.permissions import SUPERUSER_ROLE
from app.models.base import Base, TimestampMixin


class AdminUser(Base, TimestampMixin):
    __tablename__ = "oh_admin_user"
    __table_args__ = {"comment": "后台管理员"}

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="主键 ID")
    username: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, comment="登录名（唯一）"
    )
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False, comment="密码哈希")
    display_name: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="显示名称"
    )
    role: Mapped[str] = mapped_column(String(20), default="admin", nullable=False, comment="角色")
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )

    @property
    def is_superuser(self) -> bool:
        return self.role == SUPERUSER_ROLE