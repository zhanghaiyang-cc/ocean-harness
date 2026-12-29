from __future__ import annotations

from fastapi import APIRouter, Response
from sqlalchemy import select

from app.api.deps import SessionDep
from app.api.v1.deps import WorkstationKey
from app.models.skill import Skill
from app.services.oss_storage import OssError, get_oss_storage

router = APIRouter(tags=["Workstation Skills"])


@router.get("/workstation/skills")
async def list_workstation_skills(
    session: SessionDep, key: WorkstationKey, response: Response
) -> dict:
    """Skill packages this workstation key may download.

    Only active + validated packages that the key was granted are returned;
    download_url is a signed GET URL (or public link when the bucket is public).
    """
    response.headers["Cache-Control"] = "private, no-store"
    allowed = set(key.allowed_skill_ids or [])
    if not allowed:
        return {"items": []}
    rows = (
        await session.execute(
            select(Skill)
            .where(
                Skill.id.in_(allowed),
                Skill.is_active.is_(True),
                Skill.status == "ready",
                Skill.oss_key != "",
            )
            .order_by(Skill.name.asc())
        )
    ).scalars().all()

    storage = get_oss_storage()
    items = []
    for skill in rows:
        try:
            url, expires_at = storage.url_for(skill.oss_key)
        except OssError:
            continue
        items.append(
            {
                "id": skill.id,
                "slug": skill.slug or "",
                "name": skill.display_name or skill.slug or skill.name,
                "display_name": skill.display_name or skill.slug or skill.name,
                "description": skill.description,
                "version": skill.version,
                "size_bytes": skill.size_bytes,
                "sha256": skill.sha256,
                "download_url": url,
                "expires_at": expires_at,
            }
        )
    return {"items": items}
