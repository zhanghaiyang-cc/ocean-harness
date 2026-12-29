import secrets

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from mcp_hub.settings import get_settings

PUBLIC_PATHS = frozenset({"/healthz"})


class BearerGuard:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("path") in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return
        expected = get_settings().hub_token
        provided = Headers(scope=scope).get("authorization", "")
        if not expected or not secrets.compare_digest(provided, f"Bearer {expected}"):
            await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
            return
        await self.app(scope, receive, send)