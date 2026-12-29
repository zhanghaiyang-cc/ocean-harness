"""Public OAuth callback for external MCP servers.

The authorization server redirects the operator's browser here, so the route
must stay unauthenticated. A single-use state (only its sha256 lives on the
server row) ties the callback back to the pending authorization.
"""

from __future__ import annotations

import html

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse

from app.api.deps import SessionDep
from app.core.errors import ServiceError
from app.core.secret_codec import redact_secret_text
from app.mcp import ext_tools
from app.services.mcp_servers import McpServerService

router = APIRouter(prefix="/mcp-oauth", tags=["mcp-oauth"])


def _page(status: int, title: str, detail: str) -> HTMLResponse:
    body = (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{html.escape(title)}</title></head>"
        "<body style=\"font-family:system-ui,-apple-system,sans-serif;display:flex;"
        "height:100vh;align-items:center;justify-content:center;margin:0\">"
        '<main style="text-align:center;padding:24px">'
        f"<h2 style=\"margin:0 0 12px\">{html.escape(title)}</h2>"
        f'<p style="color:#666;margin:0">{html.escape(detail)}</p>'
        "</main></body></html>"
    )
    return HTMLResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


@router.get("/callback", response_class=HTMLResponse)
async def oauth_callback(
    session: SessionDep,
    state: str = Query(default=""),
    code: str = Query(default=""),
    error: str = Query(default=""),
    error_description: str = Query(default=""),
) -> HTMLResponse:
    denied = redact_secret_text(error or error_description, 200)
    try:
        service = McpServerService(session)
        if denied:
            await service.complete_authorization(state=state, code="", error=denied)
        elif not code:
            raise ServiceError("授权回调缺少 code", 400)
        else:
            await service.complete_authorization(state=state, code=code)
        await session.commit()
        await ext_tools.refresh()
    except ServiceError as exc:
        await session.rollback()
        return _page(400, "授权失败", exc.message)
    except Exception as exc:  # noqa: BLE001 - never expose internals to the browser
        await session.rollback()
        return _page(500, "授权失败", redact_secret_text(str(exc), 200))
    return _page(200, "授权成功", "服务已授权，可以关闭本页。")