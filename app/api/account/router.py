from fastapi import APIRouter

from app.api.account import routes_auth, routes_device

account_router = APIRouter()
account_router.include_router(routes_auth.router)
account_router.include_router(routes_device.router)
