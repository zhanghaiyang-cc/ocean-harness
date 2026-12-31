from __future__ import annotations

from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.models.api_key import ApiKey
from app.models.skill import Skill
from app.services.oss_storage import get_oss_storage


class SkillService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list(self, *, keyword: str = "") -> list[Skill]:
        stmt = select(Skill).order_by(Skill.created_at.desc())
        if keyword.strip():
            pattern = f"%{keyword.strip()}%"
            stmt = stmt.where(
                or_(
                    Skill.name.like(pattern),
                    Skill.slug.like(pattern),
                    Skill.display_name.like(pattern),
                    Skill.description.like(pattern),
                )
            )
        return list((await self.session.execute(stmt)).scalars().all())

    async def get(self, skill_id: str) -> Skill:
        skill = await self.session.get(Skill, skill_id)
        if skill is None:
            raise ServiceError("skill not found", 404)
        return skill

    async def create(self, data: dict[str, Any]) -> Skill:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ServiceError("name is required", 400)
        existing = (
            await self.session.execute(select(Skill).where(Skill.name == name))
        ).scalar_one_or_none()
        if existing is not None:
            raise ServiceError("skill name already exists", 409)
        skill = Skill(
            name=name,
            description=str(data.get("description") or ""),
            content=str(data.get("content") or ""),
            input_schema=data.get("input_schema"),
            is_active=bool(data.get("is_active", True)),
        )
        self.session.add(skill)
        await self.session.flush()
        await self.session.refresh(skill)
        return skill

    async def update(self, skill_id: str, data: dict[str, Any]) -> Skill:
        skill = await self.get(skill_id)
        if "name" in data and data["name"] is not None:
            name = str(data["name"]).strip()
            if not name:
                raise ServiceError("name must not be empty", 400)
            existing = (
                await self.session.execute(select(Skill).where(Skill.name == name, Skill.id != skill.id))
            ).scalar_one_or_none()
            if existing is not None:
                raise ServiceError("skill name already exists", 409)
            skill.name = name
        for field in ("description", "content"):
            if field in data and data[field] is not None:
                setattr(skill, field, str(data[field]))
        if "input_schema" in data:
            skill.input_schema = data["input_schema"]
        if "display_name" in data and data["display_name"] is not None:
            display_name = " ".join(str(data["display_name"]).split())[:128]
            if not display_name:
                raise ServiceError("display_name must not be empty", 400)
            existing = (
                await self.session.execute(
                    select(Skill).where(
                        Skill.display_name == display_name, Skill.id != skill.id
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                raise ServiceError("技能名已存在", 409)
            skill.display_name = display_name
        if "is_active" in data and data["is_active"] is not None:
            skill.is_active = bool(data["is_active"])
        await self.session.flush()
        return skill

    async def delete(self, skill_id: str) -> dict[str, int]:
        """Permanently remove a failed or deactivated package and its references.

        Active packages must be deactivated first so a working skill cannot be
        dropped by a misclick; pending packages are still being validated.
        """
        skill = await self.get(skill_id)
        if skill.status == "pending":
            raise ServiceError("技能包校验中，请等待校验结束后再删除", 409)
        if skill.is_active and skill.status != "failed":
            raise ServiceError("请先下架该技能包再删除", 409)
        deleted_objects = 0
        if skill.oss_key:
            try:
                deleted_objects = await get_oss_storage().delete_keys([skill.oss_key])
            except Exception as exc:  # noqa: BLE001 - keep the row intact on OSS failure
                raise ServiceError(f"清理 OSS 技能包失败：{exc}", 502) from exc
        removed_key_grants = 0
        api_keys = (
            await self.session.execute(
                select(ApiKey).where(ApiKey.allowed_skill_ids.is_not(None))
            )
        ).scalars().all()
        for api_key in api_keys:
            allowed = list(api_key.allowed_skill_ids or [])
            if skill_id in allowed:
                api_key.allowed_skill_ids = [item for item in allowed if item != skill_id]
                removed_key_grants += 1
        await self.session.delete(skill)
        await self.session.flush()
        return {
            "deleted_objects": deleted_objects,
            "removed_key_grants": removed_key_grants,
        }

    async def get_by_slug(self, slug: str) -> Skill | None:
        return (
            await self.session.execute(select(Skill).where(Skill.slug == slug))
        ).scalar_one_or_none()

    async def register_package(
        self,
        *,
        upload_id: str,
        version: str,
        oss_key: str,
        sha256: str,
        size_bytes: int,
        file_name: str,
    ) -> Skill:
        """Upsert a pending skill row keyed by upload; slug is filled after validation.

        Because the slug only becomes known once the zip is parsed, a re-upload is
        matched by the placeholder name (upload id). The validator then renames the
        row to the real slug and de-duplicates against any earlier version.
        """
        skill = await self.session.get(Skill, upload_id)
        if skill is None:
            skill = Skill(
                id=upload_id,
                name=f"pending-{upload_id[:8]}",
                description="",
                content="",
                is_active=True,
                version=version,
                oss_key=oss_key,
                sha256=sha256,
                size_bytes=size_bytes,
                file_name=file_name,
                status="pending",
                status_error="",
            )
            self.session.add(skill)
        else:
            skill.version = version
            skill.oss_key = oss_key
            skill.sha256 = sha256
            skill.size_bytes = size_bytes
            skill.file_name = file_name
            skill.status = "pending"
            skill.status_error = ""
        await self.session.flush()
        await self.session.refresh(skill)
        return skill

    async def deactivate(self, skill_id: str) -> Skill:
        skill = await self.get(skill_id)
        skill.is_active = False
        await self.session.flush()
        return skill


async def validate_skill_grants(session: AsyncSession, ids: list[str] | None) -> None:
    """Every granted skill id must exist and be active."""
    wanted = {str(item).strip() for item in (ids or []) if str(item).strip()}
    if not wanted:
        return
    rows = set(
        (
            await session.execute(
                select(Skill.id).where(Skill.id.in_(wanted), Skill.is_active.is_(True))
            )
        ).scalars().all()
    )
    invalid = wanted - rows
    if invalid:
        raise ServiceError("只能授权已启用的技能：" + "、".join(sorted(invalid)), 400)

