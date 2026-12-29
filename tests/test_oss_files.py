from io import BytesIO

import pytest
from openpyxl import Workbook

import app.mcp.tools.oss_files as oss_files
import app.services.oss_storage as oss_storage_module
from app.mcp.runtime import RequestActor, use_actor
from app.mcp.tools.oss_files import (
    handle_oss_get_file,
    handle_oss_put_file,
)
from app.services.executor import _missing_required
from app.services.oss_storage import OssError, build_object_key

USER = "u_11111111111111111111111111111111"
OTHER = "u_22222222222222222222222222222222"


class FakeStorage:
    def __init__(self) -> None:
        self.bucket_name = "test-bucket"
        self.objects: dict[str, bytes] = {}
        self.namespaces: set[str] = set()
        self.signed = False

    def seed(self, key: str, data: bytes = b"x") -> None:
        self.objects[key] = data
        self.namespaces.add(key.split("/", 1)[0])

    async def object_exists(self, key: str) -> bool:
        return key in self.objects

    async def namespace_exists(self, user_id: str) -> bool:
        return user_id in self.namespaces

    async def put_bytes(self, key: str, data: bytes, content_type: str) -> None:
        self.seed(key, data)

    async def get_bytes(self, key: str, *, max_bytes: int | None = None) -> bytes:
        data = self.objects[key]
        if max_bytes is not None and len(data) > max_bytes:
            raise OssError("OBJECT_TOO_LARGE", "too large")
        return data

    async def stat(self, key: str) -> dict:
        data = self.objects[key]
        return {
            "size": len(data),
            "content_type": "application/octet-stream",
            "last_modified": "Wed, 05 Nov 2026 00:00:00 GMT",
        }

    def url_for(self, key: str):
        if self.signed:
            return f"https://private.test/{key}?sig=x", "2026-11-05T01:00:00+00:00"
        return f"https://cdn.test/{key}", None


@pytest.fixture
def fake(monkeypatch):
    storage = FakeStorage()
    oss_storage_module.get_oss_storage.cache_clear()
    monkeypatch.setattr(oss_files, "get_oss_storage", lambda: storage)
    yield storage
    oss_storage_module.get_oss_storage.cache_clear()


async def call(handler, args, *, actor=USER):
    with use_actor(RequestActor(user_id=actor, session_id="s1") if actor else None):
        return await handler(args)


class BoomClient:
    def __init__(self, *args, **kwargs):
        raise AssertionError("network should not be called")


class FakeRegistry:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def execute(self, tool_id: str, arguments: dict | None):
        self.calls.append(dict(arguments or {}))
        return {
            "content": [{"type": "text", "text": "ok"}],
            "structuredContent": {"ok": True},
            "isError": False,
        }


# 1
def test_build_object_key_ok():
    assert build_object_key(USER, "a.png") == f"{USER}/a.png"


# 2


# 3


# 4


# 5
async def test_put_requires_actor(fake):
    result = await call(handle_oss_put_file, {"user_id": USER, "file_name": "a.txt", "content": "x"}, actor=None)
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "IDENTITY_MISSING"


# 6


# 7


# 8


# 9


# 10


# 11


# 12


# 13


# 14


# 15


# 16


# 17


# 18


# 19


# 20
async def test_get_rejects_cross_user_key(fake):
    result = await call(handle_oss_get_file, {"user_id": USER, "key": f"{OTHER}/a.txt"})
    assert result["structuredContent"]["code"] == "KEY_OUT_OF_SCOPE"


# 21


# 22


# 23


# 24


# 25


# 26


# 27


# 28


# 29
def test_missing_required_skips_system_fields():
    schema = {"required": ["user_id", "file_name"], "properties": {"user_id": {}, "file_name": {}}}
    assert _missing_required(schema, {}) == ["file_name"]
    assert _missing_required(schema, {"file_name": "a.txt"}) == []


# 30


# 31


# 32


def _xlsx_bytes(rows: list[list[str]]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "问答"
    for row in rows:
        sheet.append(row)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


