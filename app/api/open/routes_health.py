from __future__ import annotations

from fastapi import APIRouter

from app.api.open.schemas import OpenHealthResponse
from app.core.config import settings
from app.core.timeutils import utc_iso
from app.models.base import utcnow

router = APIRouter(tags=["Health"])


@router.get(
    "/health",
    response_model=OpenHealthResponse,
    operation_id="openHealth",
    summary="服务健康检查（无需 API Key）",
    description=(
        "供业务方探测 Ocean Harness 是否可达：不校验 X-API-Key，也不访问数据库。"
        "返回 status=ok 即表示服务进程正常响应。"
    ),
    openapi_extra={
        "x-requires-agent": False,
        "x-requires-role": False,
        "security": [],
    },
)
async def health() -> OpenHealthResponse:
    return OpenHealthResponse(
        status="ok",
        app=settings.app_name,
        env=settings.env,
        server_time=utc_iso(utcnow()) or "",
    )
