from fastapi import APIRouter, Request
from loguru import logger
from sqlalchemy import select

from app.api.deps import CurrentPrincipal, SessionDep
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.models.user import AdminUser
from app.schemas import (
    ChangePasswordRequest,
    LoginRequest,
    LoginResponse,
    UpdateProfileRequest,
    UserOut,
)
from app.services.audit import record_login
from app.services.auth import AuthService
from app.services.permissions import PermissionService

router = APIRouter(prefix="/auth", tags=["auth"])


def _user_out(
    user: AdminUser,
    permissions: frozenset[str],
    agent_scope: frozenset[str] | None,
) -> UserOut:
    return UserOut(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        role=user.role,
        is_superuser=user.is_superuser,
        permissions=sorted(permissions),
        agent_scope=None if agent_scope is None else sorted(agent_scope),
    )


async def _write_login_log(
    request: Request,
    *,
    username: str,
    user_id: int | None,
    success: bool,
    reason: str,
) -> None:
    ip = request.client.host if request.client else ""
    user_agent = request.headers.get("user-agent", "")[:256]
    try:
        async with SessionLocal() as audit_session:
            await record_login(
                audit_session,
                username=username,
                user_id=user_id,
                success=success,
                reason=reason,
                ip=ip,
                user_agent=user_agent,
            )
            await audit_session.commit()
    except Exception as exc:  # noqa: BLE001 - audit must never block login
        logger.warning("[audit] login log failed err={}", str(exc)[:200])


async def _lookup_user_id(username: str) -> int | None:
    try:
        async with SessionLocal() as probe:
            row = (
                await probe.execute(
                    select(AdminUser).where(AdminUser.username == username.strip())
                )
            ).scalar_one_or_none()
            return row.id if row else None
    except Exception:  # noqa: BLE001 - best-effort attribution
        return None


@router.post("/login", response_model=LoginResponse)
async def login(payload: LoginRequest, request: Request, session: SessionDep) -> LoginResponse:
    username = payload.username.strip()
    if not username:
        await _write_login_log(
            request,
            username="",
            user_id=None,
            success=False,
            reason="bad_credentials",
        )
        raise ServiceError("用户名或密码错误", 401)
    try:
        user, token, expires_in = await AuthService(session).authenticate(
            payload.username, payload.password
        )
    except ServiceError as exc:
        reason = "inactive" if exc.message == "账号已停用" else "bad_credentials"
        await _write_login_log(
            request,
            username=username,
            user_id=await _lookup_user_id(username),
            success=False,
            reason=reason,
        )
        raise
    await _write_login_log(
        request,
        username=user.username,
        user_id=user.id,
        success=True,
        reason="ok",
    )
    request.state.audit_actor = f"admin:{user.id}"
    permission_service = PermissionService(session)
    return LoginResponse(
        access_token=token,
        expires_in=expires_in,
        user=_user_out(
            user,
            await permission_service.permissions_for(user),
            await permission_service.agent_scope_for(user),
        ),
    )


@router.get("/me", response_model=UserOut)
async def me(principal: CurrentPrincipal) -> UserOut:
    return _user_out(principal.user, principal.permissions, principal.agent_scope)


@router.post("/change-password", response_model=UserOut)
async def change_password(
    payload: ChangePasswordRequest,
    principal: CurrentPrincipal,
    session: SessionDep,
) -> UserOut:
    await AuthService(session).change_password(
        principal.user, payload.old_password, payload.new_password
    )
    return _user_out(principal.user, principal.permissions, principal.agent_scope)


@router.put("/profile", response_model=UserOut)
async def update_profile(
    payload: UpdateProfileRequest,
    principal: CurrentPrincipal,
    session: SessionDep,
) -> UserOut:
    await AuthService(session).update_profile(principal.user, payload.display_name)
    return _user_out(principal.user, principal.permissions, principal.agent_scope)