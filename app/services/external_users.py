from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.end_user import EndUser
from app.services.end_user_ids import (
    ensure_external_user,
    find_external_user,
    normalize_external_ref,
)

MAX_EXTERNAL_USER_ID_LENGTH = 64


class ExternalUserService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def ensure(self, *, api_key_id: str, external_user_id: str) -> EndUser:
        user, _ = await ensure_external_user(
            self.session,
            api_key_id=api_key_id,
            external_user_id=external_user_id,
            source="open_api",
        )
        await self.session.commit()
        return user


__all__ = [
    "MAX_EXTERNAL_USER_ID_LENGTH",
    "ExternalUserService",
    "find_external_user",
    "normalize_external_ref",
]
