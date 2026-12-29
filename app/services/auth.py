from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ServiceError
from app.core.permissions import SUPERUSER_ROLE
from app.core.security import create_access_token, hash_password, verify_password
from app.models.user import AdminUser


class AuthService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def ensure_admin(self) -> AdminUser:
        existing = (
            await self.session.execute(
                select(AdminUser).where(AdminUser.username == settings.admin_username)
            )
        ).scalar_one_or_none()
        if existing is not None:
            if not existing.is_superuser:
                active_superusers = int(
                    (
                        await self.session.execute(
                            select(func.count())
                            .select_from(AdminUser)
                            .where(
                                AdminUser.role == SUPERUSER_ROLE,
                                AdminUser.is_active.is_(True),
                            )
                        )
                    ).scalar_one()
                    or 0
                )
                if active_superusers == 0:
                    existing.role = SUPERUSER_ROLE
                    await self.session.commit()
            return existing
        user = AdminUser(
            username=settings.admin_username,
            password_hash=hash_password(settings.admin_password),
            display_name="Administrator",
            role=SUPERUSER_ROLE,
            is_active=True,
        )
        self.session.add(user)
        await self.session.commit()
        await self.session.refresh(user)
        return user

    async def authenticate(self, username: str, password: str) -> tuple[AdminUser, str, int]:
        user = (
            await self.session.execute(select(AdminUser).where(AdminUser.username == username.strip()))
        ).scalar_one_or_none()
        if user is None or not verify_password(password, user.password_hash):
            raise ServiceError("用户名或密码错误", 401)
        if not user.is_active:
            raise ServiceError("账号已停用", 403)
        token, expires_in = create_access_token(str(user.id))
        return user, token, expires_in

    async def change_password(self, user: AdminUser, old_password: str, new_password: str) -> None:
        if not verify_password(old_password, user.password_hash):
            raise ServiceError("原密码不正确", 400)
        if len(new_password) < 6:
            raise ServiceError("新密码长度至少 6 位", 400)
        user.password_hash = hash_password(new_password)
        await self.session.commit()

    async def update_profile(self, user: AdminUser, display_name: str) -> None:
        name = display_name.strip()
        if not name:
            raise ServiceError("昵称不能为空", 400)
        if len(name) > 64:
            raise ServiceError("昵称最多 64 个字符", 400)
        user.display_name = name
        await self.session.commit()

    async def get_user(self, user_id: int) -> AdminUser:
        user = await self.session.get(AdminUser, user_id)
        if user is None or not user.is_active:
            raise ServiceError("账号不存在或已停用", 401)
        return user
