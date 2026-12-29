from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from app.api.deps import CurrentUser, require_superuser
from app.core.config import settings
from app.services.api_docs import build_api_docs

router = APIRouter(
    tags=["api-docs"], dependencies=[Depends(require_superuser)]
)


@router.get("/api-docs")
async def get_api_docs(request: Request, _user: CurrentUser) -> dict[str, Any]:
    return build_api_docs(request.app, prefix=settings.open_api_prefix)