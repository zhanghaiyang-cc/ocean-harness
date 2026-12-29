from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.core.scoping import scope_filter
from app.models.agent import Agent
from app.models.base import new_id, utcnow
from app.models.end_user import EndUser, EndUserAgent, EndUserMemory
from app.models.session import ChatSession
from app.services.audit import current_actor, record_change
from app.services.end_user_ids import (
    END_USER_ID_RE,
    new_internal_id,
    normalize_external_ref,
)
from app.services.user_memory import (
    RESERVED_INFO_KEYS,
    ensure_basic_info_skeleton,
    fit_profile_items,
    load_active_items,
    parse_profile_text,
)

MAX_PROFILE_LENGTH = 2048


def _validate_profile(value: Any) -> str:
    profile = str(value or "").strip()
    if len(profile) > MAX_PROFILE_LENGTH:
        raise ServiceError(f"用户画像不能超过 {MAX_PROFILE_LENGTH} 个字符", 400)
    return profile


def _validate_basic_info(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ServiceError("用户基本信息必须是 JSON 对象", 400)
    return value


class EndUserService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, user_id: str) -> EndUser:
        user = await self.session.get(EndUser, user_id)
        if user is None:
            raise ServiceError("无效用户", 404)
        return user

    async def get_optional(self, user_id: str) -> EndUser | None:
        return await self.session.get(EndUser, user_id)

    async def create_blank(self) -> EndUser:
        user = EndUser(
            id=new_internal_id(),
            basic_info=ensure_basic_info_skeleton(
                {}, meta={"source": "internal"}
            ),
            profile="",
        )
        self.session.add(user)
        await self.session.flush()
        await self.session.refresh(user)
        return user

    async def create(self, data: dict[str, Any]) -> EndUser:
        if str(data.get("id") or "").strip():
            raise ServiceError("用户 ID 由系统生成，不能手工指定", 400)
        basic_info = ensure_basic_info_skeleton(
            _validate_basic_info(data.get("basic_info")) or {},
            meta={"source": "internal"},
        )
        user = EndUser(
            id=new_internal_id(),
            basic_info=basic_info,
            profile=_validate_profile(data.get("profile")),
        )
        self.session.add(user)
        await self.session.flush()
        await self.session.refresh(user)
        await self._replace_profile_items(user, data.get("profile"))
        return user

    async def update(self, user_id: str, data: dict[str, Any]) -> EndUser:
        user = await self.get(user_id)
        if "basic_info" in data:
            patch = {
                key: value
                for key, value in (data.get("basic_info") or {}).items()
                if key not in RESERVED_INFO_KEYS
            }
            user.basic_info = ensure_basic_info_skeleton(
                {**(user.basic_info or {}), **patch}
            )
        if "profile" in data and data.get("profile") is not None:
            await self._replace_profile_items(user, data.get("profile"))
        await self.session.flush()
        return user

    async def _replace_profile_items(self, user: EndUser, text: Any) -> None:
        # Admin editing only ever rewrites the App profile; workstation memory
        # lives under its own scope and is managed through /v1/workstation.
        for item in await load_active_items(self.session, user.id, scope="app"):
            item.status = "deleted"
        items: list[EndUserMemory] = []
        for index, content in enumerate(parse_profile_text(str(text or ""))):
            item = EndUserMemory(
                id=new_id(),
                user_id=user.id,
                content=content,
                category="none",
                status="active",
                scope="app",
                sort_order=index,
            )
            self.session.add(item)
            items.append(item)
        fit_profile_items(user, items)
        await self.session.flush()

    async def delete(self, user_id: str) -> None:
        user = await self.get(user_id)
        count = await self.session_count(user_id)
        if count > 0:
            raise ServiceError(
                f"该用户已关联 {count} 个会话，无法删除；请先在「对话记录」删除相关会话",
                409,
            )
        agent_count = len(
            (
                await self.session.execute(
                    select(EndUserAgent.id).where(EndUserAgent.user_id == user_id)
                )
            ).scalars().all()
        )
        await record_change(
            self.session,
            actor=current_actor(),
            action="bulk_delete",
            resource_type="EndUserAgent",
            resource_id=user_id,
            label=user.external_ref or "",
            changes={"count": {"old": 0, "new": agent_count}},
            source="bulk",
        )
        await self.session.execute(
            delete(EndUserAgent).where(EndUserAgent.user_id == user_id)
        )
        await self.session.delete(user)
        await self.session.flush()

    async def list(
        self,
        *,
        keyword: str = "",
        user_ref: str = "",
        offset: int = 0,
        limit: int = 20,
        agent_ids: frozenset[str] | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
    ) -> tuple[list[EndUser], int]:
        base_conditions = []
        if agent_ids is not None:
            if not agent_ids:
                return [], 0
            visible_user_ids = (
                select(EndUserAgent.user_id)
                .where(EndUserAgent.agent_id.in_(agent_ids))
                .distinct()
            )
            base_conditions.append(EndUser.id.in_(visible_user_ids))
        if created_after is not None:
            base_conditions.append(EndUser.created_at >= created_after)
        if created_before is not None:
            base_conditions.append(EndUser.created_at < created_before)

        async def _run(
            conditions: list[Any],
        ) -> tuple[list[EndUser], int]:
            stmt = select(EndUser)
            count_stmt = select(func.count(EndUser.id))
            for condition in [*base_conditions, *conditions]:
                stmt = stmt.where(condition)
                count_stmt = count_stmt.where(condition)
            stmt = stmt.order_by(EndUser.created_at.desc())
            stmt = stmt.offset(max(0, offset)).limit(max(1, min(limit, 100)))
            rows = list((await self.session.execute(stmt)).scalars().all())
            total = int((await self.session.execute(count_stmt)).scalar_one())
            return rows, total

        ref = (user_ref or "").strip()
        ref_conditions: list[Any] = []
        if ref:
            if END_USER_ID_RE.fullmatch(ref):
                ref_conditions = [EndUser.id == ref]
            else:
                try:
                    external = normalize_external_ref(ref)
                except ServiceError:
                    # An invalid business id must not block profile search.
                    external = ""
                if external:
                    ref_conditions = [EndUser.external_ref == external]
        if ref_conditions:
            rows, total = await _run(ref_conditions)
            if total > 0 or not keyword.strip():
                return rows, total

        keyword_conditions: list[Any] = []
        if keyword.strip():
            pattern = f"%{keyword.strip()}%"
            keyword_conditions = [
                or_(
                    EndUser.id.like(pattern),
                    EndUser.profile.like(pattern),
                    cast(EndUser.basic_info, String).like(pattern),
                )
            ]
        return await _run(keyword_conditions)

    async def ensure_visible(
        self, user_id: str, agent_ids: frozenset[str] | None
    ) -> EndUser:
        user = await self.get(user_id)
        if agent_ids is None:
            return user
        if not agent_ids:
            raise ServiceError("无权访问该用户", 403)
        visible = (
            await self.session.execute(
                select(EndUserAgent.id)
                .where(
                    EndUserAgent.user_id == user_id,
                    EndUserAgent.agent_id.in_(agent_ids),
                )
                .limit(1)
            )
        ).first()
        if visible is None:
            raise ServiceError("无权访问该用户", 403)
        return user

    async def record_agent_usage(
        self, user_id: str, agent_id: str, at: datetime | None = None
    ) -> None:
        if not user_id or not agent_id:
            return
        seen = at or utcnow()
        row = (
            await self.session.execute(
                select(EndUserAgent).where(
                    EndUserAgent.user_id == user_id,
                    EndUserAgent.agent_id == agent_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            self.session.add(
                EndUserAgent(
                    user_id=user_id,
                    agent_id=agent_id,
                    first_seen_at=seen,
                    last_seen_at=seen,
                )
            )
        else:
            row.last_seen_at = seen
        await self.session.flush()

    async def agents_for_users(
        self, user_ids: list[str], *, agent_ids: frozenset[str] | None = None
    ) -> dict[str, dict[str, list[str]]]:
        if not user_ids:
            return {}
        rows = (
            await self.session.execute(
                select(EndUserAgent.user_id, EndUserAgent.agent_id).where(
                    EndUserAgent.user_id.in_(user_ids),
                    *scope_filter(EndUserAgent.agent_id, agent_ids),
                )
            )
        ).all()
        result: dict[str, dict[str, list[str]]] = {
            user_id: {"agent_ids": [], "agent_names": []} for user_id in user_ids
        }
        known_ids: set[str] = set()
        for user_id, agent_id in rows:
            item = result.setdefault(
                str(user_id), {"agent_ids": [], "agent_names": []}
            )
            item["agent_ids"].append(str(agent_id))
            known_ids.add(str(agent_id))
        names: dict[str, str] = {}
        if known_ids:
            name_rows = (
                await self.session.execute(
                    select(Agent.id, Agent.name).where(Agent.id.in_(known_ids))
                )
            ).all()
            names = {str(row[0]): str(row[1]) for row in name_rows}
        for item in result.values():
            item["agent_ids"] = sorted(
                dict.fromkeys(item["agent_ids"]), key=lambda key: names.get(key, key)
            )
            item["agent_names"] = [names.get(key, key) for key in item["agent_ids"]]
        return result

    async def session_count(
        self, user_id: str, *, agent_ids: frozenset[str] | None = None
    ) -> int:
        return int(
            (
                await self.session.execute(
                    select(func.count(ChatSession.id)).where(
                        ChatSession.user_id == user_id,
                        *scope_filter(ChatSession.agent_id, agent_ids),
                    )
                )
            ).scalar_one()
        )

    async def session_counts(
        self, user_ids: list[str], *, agent_ids: frozenset[str] | None = None
    ) -> dict[str, int]:
        if not user_ids:
            return {}
        rows = (
            await self.session.execute(
                select(ChatSession.user_id, func.count(ChatSession.id))
                .where(
                    ChatSession.user_id.in_(user_ids),
                    *scope_filter(ChatSession.agent_id, agent_ids),
                )
                .group_by(ChatSession.user_id)
            )
        ).all()
        return {str(user_id): int(count) for user_id, count in rows if user_id}