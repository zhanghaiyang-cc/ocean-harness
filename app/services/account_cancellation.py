from __future__ import annotations

from datetime import UTC
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.models.base import utcnow
from app.models.collaboration import CollabCommand, CollabDevice
from app.models.device import Device, DeviceEnrollSession
from app.models.end_user import (
    EndUser,
    EndUserEnterprise,
    EndUserMemory,
    EndUserMemoryExtraction,
)
from app.models.end_user_account import EndUserAccount
from app.models.end_user_cancellation import EndUserCancellation
from app.models.handoff import MessageOutbox
from app.models.scheduled_task import (
    ScheduledTask,
    ScheduledTaskDraft,
    ScheduledTaskResult,
)
from app.models.session import ChatSession
from app.models.vault import Vault
from app.models.workstation_config import WorkstationConfig
from app.services import end_user_accounts as accounts

SHANGHAI = ZoneInfo("Asia/Shanghai")


def shanghai_date(value) -> str:
    return value.replace(tzinfo=UTC).astimezone(SHANGHAI).strftime("%Y%m%d")


async def _logical_delete_user_data(session: AsyncSession, user_id: str, now) -> None:
    await accounts.revoke_all_tokens(session, user_id, reason="cancelled")
    await session.execute(
        update(Device)
        .where(Device.user_id == user_id, Device.status != "revoked")
        .values(
            status="revoked",
            revoked_at=now,
            revoked_reason="account_cancelled",
        )
    )
    await session.execute(
        update(DeviceEnrollSession)
        .where(
            DeviceEnrollSession.user_id == user_id,
            DeviceEnrollSession.consumed_at.is_(None),
        )
        .values(consumed_at=now)
    )
    await session.execute(
        update(ChatSession)
        .where(ChatSession.user_id == user_id, ChatSession.status != "deleted")
        .values(status="deleted")
    )
    await session.execute(
        update(MessageOutbox)
        .where(
            MessageOutbox.user_id == user_id,
            MessageOutbox.status == "pending",
        )
        .values(status="cancelled", cancelled_at=now)
    )
    await session.execute(
        update(EndUserMemory)
        .where(EndUserMemory.user_id == user_id, EndUserMemory.status != "deleted")
        .values(status="deleted")
    )
    await session.execute(
        update(EndUserMemoryExtraction)
        .where(
            EndUserMemoryExtraction.user_id == user_id,
            EndUserMemoryExtraction.status.in_(("pending", "running")),
        )
        .values(status="cancelled", error="account_cancelled")
    )
    await session.execute(
        update(ScheduledTask)
        .where(
            ScheduledTask.end_user_id == user_id,
            ScheduledTask.status.in_(("enabled", "paused")),
        )
        .values(status="cancelled", next_run_at=None)
    )
    await session.execute(
        update(ScheduledTaskDraft)
        .where(
            ScheduledTaskDraft.end_user_id == user_id,
            ScheduledTaskDraft.status == "pending",
        )
        .values(status="cancelled")
    )
    await session.execute(
        update(ScheduledTaskResult)
        .where(
            ScheduledTaskResult.end_user_id == user_id,
            ScheduledTaskResult.status == "running",
        )
        .values(status="cancelled", error="account_cancelled")
    )
    await session.execute(
        update(EndUserEnterprise)
        .where(
            EndUserEnterprise.user_id == user_id,
            EndUserEnterprise.deleted_at.is_(None),
        )
        .values(deleted_at=now)
    )
    await session.execute(
        update(CollabDevice)
        .where(CollabDevice.user_id == user_id)
        .values(collab_enabled=False)
    )
    await session.execute(
        update(CollabCommand)
        .where(
            CollabCommand.user_id == user_id,
            CollabCommand.status.in_(("pending", "dispatched")),
        )
        .values(status="expired", finished_at=now, error="account_cancelled")
    )
    await session.execute(
        update(Vault)
        .where(Vault.owner_id == user_id, Vault.status == "active")
        .values(status="revoked")
    )
    await session.execute(
        delete(WorkstationConfig).where(WorkstationConfig.user_id == user_id)
    )
    await session.flush()


async def cancel_account(
    session: AsyncSession, *, user_id: str, code: str
) -> EndUserCancellation:
    row = (
        await session.execute(
            select(EndUserAccount)
            .where(EndUserAccount.user_id == user_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    account = accounts.ensure_account_active(row)
    email = (account.email or "").strip().lower()
    if not email:
        raise ServiceError("账号未绑定邮箱", 400)

    now = utcnow()
    cancel_date = shanghai_date(now)
    same_day = (
        await session.execute(
            select(EndUserCancellation.id).where(
                EndUserCancellation.original_email == email,
                EndUserCancellation.cancel_date == cancel_date,
            )
        )
    ).first()
    if same_day is not None:
        raise ServiceError(accounts.CANCEL_DAILY_LIMIT_MESSAGE, 409)
    total = int(
        (
            await session.execute(
                select(func.count(EndUserCancellation.id)).where(
                    EndUserCancellation.original_email == email
                )
            )
        ).scalar_one()
        or 0
    )
    if total >= 2:
        raise ServiceError(accounts.CANCEL_MAX_COUNT_MESSAGE, 409)

    await accounts._consume_code(
        session, email=email, scene=accounts.CANCEL_ACCOUNT_SCENE, code=code
    )
    record = EndUserCancellation(
        user_id=user_id,
        original_email=email,
        cancel_date=cancel_date,
        cancelled_at=now,
    )
    session.add(record)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ServiceError(accounts.CANCEL_DAILY_LIMIT_MESSAGE, 409) from exc

    account.status = accounts.ACCOUNT_CANCELLED
    account.cancelled_at = now
    account.email = None
    account.phone = None
    account.nickname = ""
    account.password_hash = ""
    account.email_verified_at = None
    account.failed_login_attempts = 0
    account.locked_until = None
    account.allowed_agent_ids = []
    account.allowed_scenario_ids = []
    account.allowed_provider_keys = []

    user = await session.get(EndUser, user_id)
    if user is not None:
        user.deleted_at = now
        user.basic_info = None
        user.profile = ""
        user.workstation_profile = ""

    await _logical_delete_user_data(session, user_id, now)
    await session.flush()
    return record
