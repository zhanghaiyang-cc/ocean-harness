from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.core.permissions import (
    ALL_PERMISSION_KEYS,
    PERMISSION_MAP,
    SCOPE_REQUIRED,
    expand,
)
from app.models.admin_permission import AdminAgentScope, AdminUserPermission
from app.models.agent import Agent
from app.models.user import AdminUser
from app.services.audit import current_actor, record_change


def expand_permissions(keys: Iterable[str]) -> frozenset[str]:
    try:
        return expand(keys)
    except ValueError as exc:
        raise ServiceError(str(exc), 400) from exc


class PermissionService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def permissions_for(self, user: AdminUser) -> frozenset[str]:
        if user.is_superuser:
            return ALL_PERMISSION_KEYS
        rows = (
            await self.session.execute(
                select(AdminUserPermission.permission_key).where(
                    AdminUserPermission.user_id == user.id
                )
            )
        ).scalars().all()
        return expand_permissions(key for key in rows if key in PERMISSION_MAP)

    async def agent_scope_for(self, user: AdminUser) -> frozenset[str] | None:
        if user.is_superuser:
            return None
        rows = (
            await self.session.execute(
                select(AdminAgentScope.agent_id).where(AdminAgentScope.user_id == user.id)
            )
        ).scalars().all()
        return frozenset(rows)

    async def set_permissions(self, user_id: int, keys: Iterable[str]) -> None:
        old_keys = await self._current_permission_keys(user_id)
        new_keys = sorted(expand_permissions(keys))
        await self.session.execute(
            delete(AdminUserPermission).where(AdminUserPermission.user_id == user_id)
        )
        for key in new_keys:
            self.session.add(AdminUserPermission(user_id=user_id, permission_key=key))
        await self.session.flush()
        added = sorted(set(new_keys) - set(old_keys))
        removed = sorted(set(old_keys) - set(new_keys))
        await record_change(
            self.session,
            actor=current_actor(),
            action="update",
            resource_type="AdminUserPermission",
            resource_id=str(user_id),
            label="",
            changes={
                "permissions": {"old": old_keys, "new": new_keys},
                "added": {"old": [], "new": added},
                "removed": {"old": removed, "new": []},
            },
            source="api",
        )

    async def set_agent_scope(self, user_id: int, agent_ids: Iterable[str]) -> None:
        old_scope = await self._current_agent_scope(user_id)
        unique = list(dict.fromkeys(agent_id for agent_id in agent_ids if agent_id))
        if unique:
            existing = set(
                (
                    await self.session.execute(select(Agent.id).where(Agent.id.in_(unique)))
                ).scalars().all()
            )
            missing = [agent_id for agent_id in unique if agent_id not in existing]
            if missing:
                raise ServiceError(f"Agent 不存在: {', '.join(missing)}", 400)
        await self.session.execute(
            delete(AdminAgentScope).where(AdminAgentScope.user_id == user_id)
        )
        for agent_id in unique:
            self.session.add(AdminAgentScope(user_id=user_id, agent_id=agent_id))
        await self.session.flush()
        await record_change(
            self.session,
            actor=current_actor(),
            action="update",
            resource_type="AdminAgentScope",
            resource_id=str(user_id),
            label="",
            changes={"agent_scope": {"old": old_scope, "new": unique}},
            source="api",
        )

    async def validate_assignment(
        self, keys: Iterable[str], agent_ids: Iterable[str]
    ) -> frozenset[str]:
        expanded = expand_permissions(keys)
        unique_agents = [agent_id for agent_id in agent_ids if agent_id]
        if expanded & SCOPE_REQUIRED and not unique_agents:
            raise ServiceError(
                "授予 Agent / Agent 统计 / 会话 / 调试权限时，至少需要选择一个 Agent",
                400,
            )
        return expanded

    async def clear(self, user_id: int) -> None:
        old_keys = await self._current_permission_keys(user_id)
        old_scope = await self._current_agent_scope(user_id)
        await self.session.execute(
            delete(AdminUserPermission).where(AdminUserPermission.user_id == user_id)
        )
        await self.session.execute(
            delete(AdminAgentScope).where(AdminAgentScope.user_id == user_id)
        )
        await self.session.flush()
        await record_change(
            self.session,
            actor=current_actor(),
            action="update",
            resource_type="AdminUserPermission",
            resource_id=str(user_id),
            label="",
            changes={"permissions": {"old": old_keys, "new": []}},
            source="api",
        )
        await record_change(
            self.session,
            actor=current_actor(),
            action="update",
            resource_type="AdminAgentScope",
            resource_id=str(user_id),
            label="",
            changes={"agent_scope": {"old": old_scope, "new": []}},
            source="api",
        )

    async def add_agent(self, user_id: int, agent_id: str) -> None:
        existing = (
            await self.session.execute(
                select(AdminAgentScope.id).where(
                    AdminAgentScope.user_id == user_id,
                    AdminAgentScope.agent_id == agent_id,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            self.session.add(AdminAgentScope(user_id=user_id, agent_id=agent_id))
            await self.session.flush()

    async def remove_agent(self, agent_id: str) -> None:
        affected_users = sorted(
            set(
                (
                    await self.session.execute(
                        select(AdminAgentScope.user_id).where(
                            AdminAgentScope.agent_id == agent_id
                        )
                    )
                ).scalars().all()
            )
        )
        await self.session.execute(
            delete(AdminAgentScope).where(AdminAgentScope.agent_id == agent_id)
        )
        await self.session.flush()
        if affected_users:
            await record_change(
                self.session,
                actor=current_actor(),
                action="update",
                resource_type="AdminAgentScope",
                resource_id=agent_id,
                label="",
                changes={"agent_scope": {"old": affected_users, "new": []}},
                source="api",
            )

    async def _current_permission_keys(self, user_id: int) -> list[str]:
        rows = (
            await self.session.execute(
                select(AdminUserPermission.permission_key).where(
                    AdminUserPermission.user_id == user_id
                )
            )
        ).scalars().all()
        return sorted(rows)

    async def _current_agent_scope(self, user_id: int) -> list[str]:
        rows = (
            await self.session.execute(
                select(AdminAgentScope.agent_id).where(AdminAgentScope.user_id == user_id)
            )
        ).scalars().all()
        return sorted(rows)