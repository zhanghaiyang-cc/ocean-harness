from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import (
    CurrentUser,
    SessionDep,
    require_any_permission,
    require_permission,
)
from app.core.errors import ServiceError
from app.schemas import (
    SkillCreate,
    SkillDownloadUrlOut,
    SkillList,
    SkillOut,
    SkillPackageRegisterOut,
    SkillPackageRegisterRequest,
    SkillPackageStatusOut,
    SkillUpdate,
    SkillUpdatePackageRequest,
    SkillUploadPolicyOut,
    SkillUploadPolicyRequest,
)
from app.services import skill_packages
from app.services.skills import SkillService

router = APIRouter(tags=["skills"])

MANAGE = require_permission("skill:manage")


@router.get(
    "/skills",
    response_model=SkillList,
    dependencies=[Depends(require_any_permission("skill:view", "agent:view"))],
)
async def list_skills(
    session: SessionDep, _user: CurrentUser, keyword: str = ""
) -> SkillList:
    skills = await SkillService(session).list(keyword=keyword)
    items = [SkillOut.model_validate(skill) for skill in skills]
    return SkillList(items=items, total=len(items))


@router.post(
    "/skills",
    response_model=SkillOut,
    dependencies=[Depends(require_permission("skill:manage"))],
)
async def create_skill(
    payload: SkillCreate, session: SessionDep, _user: CurrentUser
) -> SkillOut:
    skill = await SkillService(session).create(payload.model_dump())
    await session.commit()
    return SkillOut.model_validate(skill)


@router.post(
    "/skills/upload-policy",
    response_model=SkillUploadPolicyOut,
    dependencies=[Depends(require_permission("skill:manage"))],
)
async def upload_policy(
    payload: SkillUploadPolicyRequest, _user: CurrentUser
) -> SkillUploadPolicyOut:
    oss_key = skill_packages.oss_key_for_upload(payload.upload_id)
    policy = skill_packages.build_upload_policy(oss_key=oss_key, sha256=payload.sha256)
    return SkillUploadPolicyOut(
        host=policy["host"], fields=policy["fields"], oss_key=oss_key
    )


@router.post(
    "/skills/packages",
    response_model=SkillPackageRegisterOut,
    dependencies=[Depends(require_permission("skill:manage"))],
)
async def register_package(
    payload: SkillPackageRegisterRequest, session: SessionDep, _user: CurrentUser
) -> SkillPackageRegisterOut:
    oss_key = skill_packages.oss_key_for_upload(payload.upload_id)
    skill = await SkillService(session).register_package(
        upload_id=payload.upload_id,
        version=payload.version,
        oss_key=oss_key,
        sha256=payload.sha256,
        size_bytes=payload.size_bytes,
        file_name=payload.file_name,
    )
    await session.commit()
    skill_packages.schedule_validation(skill)
    return SkillPackageRegisterOut(skill_id=skill.id, status=skill.status)


@router.get(
    "/skills/{skill_id}/status",
    response_model=SkillPackageStatusOut,
    dependencies=[Depends(require_permission("skill:manage"))],
)
async def skill_status(
    skill_id: str, session: SessionDep, _user: CurrentUser
) -> SkillPackageStatusOut:
    skill = await SkillService(session).get(skill_id)
    # Self-heal: a pending row whose in-memory task was lost (process restart)
    # is re-queued on read, so it never hangs forever.
    if skill.status == "pending" and skill.oss_key:
        if (skill_packages.task_status(skill_id) or {}).get("status") != "pending":
            skill_packages.schedule_validation(skill, update=bool(skill.pending_update))
    return SkillPackageStatusOut(
        skill_id=skill.id, status=skill.status, status_error=skill.status_error
    )


@router.post(
    "/skills/{skill_id}/update-package",
    response_model=SkillPackageRegisterOut,
    dependencies=[Depends(require_permission("skill:manage"))],
)
async def update_package(
    skill_id: str,
    payload: SkillUpdatePackageRequest,
    session: SessionDep,
    _user: CurrentUser,
) -> SkillPackageRegisterOut:
    if not payload.file_name.lower().endswith(".zip"):
        raise ServiceError("技能包只接受 .zip 压缩包", 400)
    skill = await SkillService(session).get(skill_id)
    if not skill.slug:
        raise ServiceError("该技能还没有可更新的技能包", 400)
    oss_key = skill_packages.oss_key_for_upload(payload.upload_id)
    skill.pending_update = {
        "oss_key": oss_key,
        "sha256": payload.sha256,
        "size_bytes": payload.size_bytes,
        "file_name": payload.file_name,
    }
    skill.status = "pending"
    skill.status_error = ""
    await session.commit()
    skill_packages.clear_task(skill_id)
    skill_packages.schedule_validation(skill, update=True)
    return SkillPackageRegisterOut(skill_id=skill.id, status=skill.status)


@router.get(
    "/skills/{skill_id}/download",
    response_model=SkillDownloadUrlOut,
    dependencies=[Depends(require_permission("skill:view"))],
)
async def download_skill(skill_id: str, session: SessionDep, _user: CurrentUser) -> SkillDownloadUrlOut:
    skill = await SkillService(session).get(skill_id)
    if not skill.oss_key:
        raise ServiceError("该技能没有可下载的技能包", 404)
    url, _ = skill_packages.get_oss_storage().url_for(skill.oss_key)
    return SkillDownloadUrlOut(url=url, file_name=skill.file_name or f"{skill.slug or 'skill'}.zip")


@router.put(
    "/skills/{skill_id}",
    response_model=SkillOut,
    dependencies=[Depends(require_permission("skill:manage"))],
)
async def update_skill(
    skill_id: str,
    payload: SkillUpdate,
    session: SessionDep,
    _user: CurrentUser,
) -> SkillOut:
    skill = await SkillService(session).update(
        skill_id, payload.model_dump(exclude_unset=True)
    )
    await session.commit()
    return SkillOut.model_validate(skill)


@router.delete(
    "/skills/{skill_id}", dependencies=[Depends(require_permission("skill:manage"))]
)
async def delete_skill(
    skill_id: str, session: SessionDep, _user: CurrentUser
) -> dict[str, Any]:
    result = await SkillService(session).delete(skill_id)
    skill_packages.clear_task(skill_id)
    await session.commit()
    return {"ok": True, **result}
