from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import FileResponse, Response

from app.services import kb_images

router = APIRouter(prefix="/kb-assets", tags=["kb-assets"])


@router.get("/{token}")
async def read_kb_asset(token: str) -> Response:
    """Signed, unauthenticated image access for KB chunks and vision models."""

    payload = kb_images.verify_image_token(token)
    if payload is None:
        return Response(status_code=404)
    path = kb_images.image_path(
        payload["kb_id"], payload["file_id"], payload["image_id"], payload["ext"]
    )
    if path is None:
        return Response(status_code=404)
    return FileResponse(
        path,
        media_type=kb_images.image_mime(payload["ext"]),
        headers={
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
        },
    )