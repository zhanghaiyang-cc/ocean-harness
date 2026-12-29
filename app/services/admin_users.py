from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.core.permissions import ADMIN_ROLE, SUPERUSER_ROLE
from app.core.security import hash_password
from app.models.admin_permission import AdminAgentScope, AdminUserPermission
from app.models.user import AdminUser
from app.services.permissions import PermissionService


class AdminUserService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list(
        self, *, keyword: str = "", offset: int = 0, limit: int = 20
    ) -> tuple[list[AdminUser], int]:
        conditions = []
        if keyword.strip():
            like = f"%{keyword.strip()}%"
            conditions.append(
                or_(AdminUser.username.like(like), AdminUser.display_name.like(like))
            )
        stmt = select(AdminUser)
        count_stmt = select(func.count(AdminUser.id))
        for condition in conditions:
            stmt = stmt.where(condition)
            count_stmt = count_stmt.where(condition)
        stmt = (
            stmt.order_by(AdminUser.id.asc())
            .offset(max(0, offset))
            .limit(max(1, min(limit, 100)))
        )
        rows = list((await self.session.execute(stmt)).scalars().all())
        total = int((await self.session.execute(count_stmt)).scalar_one())
        return rows, total

    async def get(self, user_id: int) -> AdminUser:
        user = await self.session.get(AdminUser, user_id)
        if user is None:
            raise ServiceError("管理员不存在", 404)
        return user

    async def describe_many(
        self, users: list[AdminUser]
    ) -> list[tuple[AdminUser, list[str], list[str]]]:
        if not users:
            return []
        ids = [user.id for user in users]
        permission_rows = (
            await self.session.execute(
                select(
                    AdminUserPermission.user_id, AdminUserPermission.permission_key
                ).where(AdminUserPermission.user_id.in_(ids))
            )
        ).all()
        agent_rows = (
            await self.session.execute(
                select(AdminAgentScope.user_id, AdminAgentScope.agent_id).where(
                    AdminAgentScope.user_id.in_(ids)
                )
            )
        ).all()
        permissions: dict[int, list[str]] = {}
        for user_id, key in permission_rows:
            permissions.setdefault(int(user_id), []).append(str(key))
        agents: dict[int, list[str]] = {}
        for user_id, agent_id in agent_rows:
            agents.setdefault(int(user_id), []).append(str(agent_id))
        return [
            (
                user,
                sorted(permissions.get(user.id, [])),
                sorted(agents.get(user.id, [])),
            )
            for user in users
        ]

    async def describe_one(
        self, user: AdminUser
    ) -> tuple[AdminUser, list[str], list[str]]:
        described = await self.describe_many([user])
        return described[0]

    async def create(
        self,
        *,
        username: str,
        password: str,
        display_name: str = "",
        is_active: bool = True,
        is_superuser: bool = False,
        permissions: Iterable[str] = (),
        agent_ids: Iterable[str] = (),
    ) -> tuple[AdminUser, list[str], list[str]]:
        normalized_username = username.strip()
        if not normalized_username:
            raise ServiceError("用户名不能为空", 400)
        if len(password) < 6:
            raise ServiceError("密码长度至少 6 位", 400)
        existing = (
            await self.session.execute(
                select(AdminUser.id).where(AdminUser.username == normalized_username)
            )
        ).scalar_one_or_none()
        if existing is not None:
            raise ServiceError("用户名已存在", 409)

        permission_service = PermissionService(self.session)
        normalized_agents = list(dict.fromkeys(a for a in agent_ids if a))
        expanded: frozenset[str] = frozenset()
        if not is_superuser:
            expanded = await permission_service.validate_assignment(
                permissions, normalized_agents
            )

        user = AdminUser(
            username=normalized_username,
            password_hash=hash_password(password),
            display_name=display_name.strip(),
            role=SUPERUSER_ROLE if is_superuser else ADMIN_ROLE,
            is_active=is_active,
        )
        self.session.add(user)
        await self.session.flush()
        if not is_superuser:
            await permission_service.set_permissions(user.id, expanded)
            await permission_service.set_agent_scope(user.id, normalized_agents)
        return user, sorted(expanded), sorted(normalized_agents)

    async def update(
        self,
        user_id: int,
        *,
        current_user_id: int,
        display_name: str | None = None,
        is_active: bool | None = None,
        is_superuser: bool | None = None,
        permissions: Iterable[str] | None = None,
        agent_ids: Iterable[str] | None = None,
    ) -> tuple[AdminUser, list[str], list[str]]:
        user = await self.get(user_id)
        permission_service = PermissionService(self.session)

        if display_name is not None:
            user.display_name = display_name.strip()

        if is_active is not None and is_active != user.is_active:
            if user.id == current_user_id and not is_active:
                raise ServiceError("不能停用自己的账号", 400)
            if user.is_superuser and not is_active:
                await self._ensure_not_last_superuser(user)
            user.is_active = is_active

        if is_superuser is not None and is_superuser != user.is_superuser:
            if user.id == current_user_id and not is_superuser:
                raise ServiceError("不能取消自己的超级管理员身份", 400)
            if user.is_superuser and not is_superuser:
                await self._ensure_not_last_superuser(user)
            user.role = SUPERUSER_ROLE if is_superuser else ADMIN_ROLE

        if user.is_superuser:
            await permission_service.clear(user.id)
            await self.session.flush()
            return user, [], []

        effective_permissions = (
            list(permissions)
            if permissions is not None
            else await self._current_permissions(user.id)
        )
        effective_agents = (
            list(agent_ids)
            if agent_ids is not None
            else await self._current_agents(user.id)
        )
        expanded = await permission_service.validate_assignment(
            effective_permissions, effective_agents
        )
        await permission_service.set_permissions(user.id, expanded)
        await permission_service.set_agent_scope(user.id, effective_agents)
        await self.session.flush()
        return user, sorted(expanded), sorted(dict.fromkeys(effective_agents))

    async def reset_password(self, user_id: int, new_password: str) -> None:
        if len(new_password) < 6:
            raise ServiceError("新密码长度至少 6 位", 400)
        user = await self.get(user_id)
        user.password_hash = hash_password(new_password)
        await self.session.flush()

    async def delete(self, user_id: int, *, current_user_id: int) -> None:
        user = await self.get(user_id)
        if user.id == current_user_id:
            raise ServiceError("不能删除自己的账号", 400)
        if user.is_superuser and user.is_active:
            await self._ensure_not_last_superuser(user)
        await PermissionService(self.session).clear(user.id)
        await self.session.delete(user)
        await self.session.flush()

    async def _ensure_not_last_superuser(self, user: AdminUser) -> None:
        remaining = int(
            (
                await self.session.execute(
                    select(func.count())
                    .select_from(AdminUser)
                    .where(
                        AdminUser.role == SUPERUSER_ROLE,
                        AdminUser.is_active.is_(True),
                        AdminUser.id != user.id,
                    )
                )
            ).scalar_one()
            or 0
        )
        if remaining == 0:
            raise ServiceError("至少需要保留一个启用中的超级管理员", 400)

    async def _current_permissions(self, user_id: int) -> list[str]:
        rows = (
            await self.session.execute(
                select(AdminUserPermission.permission_key).where(
                    AdminUserPermission.user_id == user_id
                )
            )
        ).scalars().all()
        return [str(row) for row in rows]

    async def _current_agents(self, user_id: int) -> list[str]:
        rows = (
            await self.session.execute(
                select(AdminAgentScope.agent_id).where(AdminAgentScope.user_id == user_id)
            )
        ).scalars().all()
        return [str(row) for row in rows]