from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.clock import TimeContext
from app.core.config import settings
from app.core.database import SessionLocal
from app.main import app
from app.models.agent import Agent, AgentScenario
from app.models.base import Base
from app.models.end_user import EndUser, EndUserMemory, EndUserMemoryExtraction
from app.services.auth import AuthService
from app.services.user_memory import (
    MemoryCandidate,
    MemoryExtraction,
    MemoryRelation,
    ProfileCompression,
    ProfileMergeResult,
    UserMemoryExtractor,
    apply_info_items,
    ensure_basic_info_skeleton,
    is_denied,
    load_active_items,
    normalize_memory_config,
    parse_profile_text,
    render_profile,
)


class FakeMemoryModel:
    def __init__(
        self,
        extraction: MemoryExtraction | None = None,
        merge: ProfileMergeResult | None = None,
        compression: ProfileCompression | None = None,
        relation: Any = None,
        error: Exception | None = None,
    ) -> None:
        self.extraction = extraction or MemoryExtraction(items=[])
        self.merge = merge or ProfileMergeResult(ops=[])
        self.compression = compression or ProfileCompression(items=[])
        self.relation = relation
        self.error = error
        self.calls: list[str] = []
        self.methods: list[str | None] = []
        self.messages: list[Any] = []

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
        self.methods.append(kwargs.get("method"))
        payload = {
            MemoryExtraction: self.extraction,
            ProfileMergeResult: self.merge,
            ProfileCompression: self.compression,
        }.get(schema)
        model = self

        class _Structured:
            async def ainvoke(self, messages: Any) -> Any:
                model.calls.append(schema.__name__)
                model.messages.append(messages)
                if model.error is not None:
                    raise model.error
                if schema.__name__ == "MemoryRelation":
                    relation = model.relation
                    if callable(relation):
                        return relation(messages)
                    return relation if relation is not None else MemoryRelation()
                return payload

        return _Structured()


@pytest.fixture
async def client(prepared_db):
    async with SessionLocal() as session:
        await AuthService(session).ensure_admin()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _login(
    client: AsyncClient, username: str = "admin", password: str = "admin123"
) -> dict[str, str]:
    response = await client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _extractor(model: FakeMemoryModel) -> UserMemoryExtractor:
    return UserMemoryExtractor(model_factory=lambda **_kwargs: model)


async def _setup_extraction(
    session, *, uid: str = "u-ext", denied: list[str] | None = None
) -> tuple[str, str, str]:
    agent = Agent(name=f"memory-agent-{uid}", system_prompt="")
    session.add(agent)
    await session.flush()
    memory_config: dict[str, Any] = {"enabled": True}
    if denied is not None:
        memory_config["denied_categories"] = denied
    scenario = AgentScenario(
        agent_id=agent.id, name=f"memory-scn-{uid}", extra={"memory": memory_config}
    )
    session.add(scenario)
    await session.flush()
    user = EndUser(
        id=uid,
        basic_info=ensure_basic_info_skeleton({}, meta={"source": "internal"}),
        profile="",
    )
    session.add(user)
    await session.commit()
    return user.id, agent.id, scenario.id


async def _run_extractor(
    model: FakeMemoryModel,
    user_id: str,
    agent_id: str,
    scenario_id: str,
    *,
    message_id: int = 1,
    message: str = "我18岁了，喜欢吃葡萄",
    time_context: TimeContext | None = None,
) -> None:
    await _extractor(model).run(
        user_id=user_id,
        agent_id=agent_id,
        scenario_id=scenario_id,
        session_id="sess-1",
        user_message_id=message_id,
        user_message=message,
        history=[],
        time_context=time_context,
    )


async def _ledger_row(
    user_id: str, *, message_id: int = 1
) -> EndUserMemoryExtraction | None:
    async with SessionLocal() as db:
        return (
            await db.execute(
                select(EndUserMemoryExtraction).where(
                    EndUserMemoryExtraction.user_id == user_id,
                    EndUserMemoryExtraction.session_id == "sess-1",
                    EndUserMemoryExtraction.user_message_id == message_id,
                )
            )
        ).scalar_one_or_none()


async def _active_items(user_id: str) -> list[EndUserMemory]:
    async with SessionLocal() as db:
        return await load_active_items(db, user_id)


async def _fresh_user(user_id: str) -> EndUser | None:
    async with SessionLocal() as db:
        return await db.get(EndUser, user_id)


async def test_tables_exist() -> None:
    assert "oh_end_user_memory" in Base.metadata.tables
    assert "oh_end_user_memory_extraction" in Base.metadata.tables


async def test_list_fields_cap_and_fifo() -> None:
    info = ensure_basic_info_skeleton({"hobbies": [f"h{i}" for i in range(12)]})
    assert info["hobbies"] == [f"h{i}" for i in range(10)]

    updated, changes = apply_info_items(
        info,
        [MemoryCandidate(target="info", field="hobbies", value="x", confidence=0.9)],
    )
    assert len(updated["hobbies"]) == 10
    assert updated["hobbies"][-1] == "x"
    assert updated["hobbies"][0] == "h1"
    assert changes[0]["field"] == "hobbies"


async def test_scalar_overwrite() -> None:
    info = ensure_basic_info_skeleton({})
    candidates = [
        MemoryCandidate(target="info", field="age", value="18岁", confidence=0.9),
        MemoryCandidate(target="info", field="age", value="18", confidence=0.9),
    ]
    updated, changes = apply_info_items(info, candidates)
    assert updated["age"] == "18"
    assert len(changes) == 1


async def test_profile_parse_and_render() -> None:
    assert parse_profile_text("1. 用英文\n2. 保持简洁") == ["用英文", "保持简洁"]
    assert parse_profile_text("2024年目标\n下一步计划") == ["2024年目标", "下一步计划"]
    assert parse_profile_text("1. 重复\n1. 重复\n") == ["重复"]

    user = EndUser(id="u-render", basic_info={}, profile="")
    items = [
        EndUserMemory(
            id="b", user_id="u-render", content="保持简洁", status="active", sort_order=1
        ),
        EndUserMemory(
            id="a", user_id="u-render", content="用英文", status="active", sort_order=0
        ),
    ]
    text = render_profile(user, items)
    assert text == "1. 用英文\n2. 保持简洁"
    assert user.profile == text


async def test_sensitive_filter_default_all_denied(session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "memory_extraction_enabled", True)
    config = normalize_memory_config(None, strict=False)
    assert config["enabled"] is True
    assert config["denied_categories"] == [
        "identity",
        "health",
        "finance",
        "credentials",
        "sensitive_attributes",
    ]
    denied = set(config["denied_categories"])
    assert is_denied("none", "allergies", denied) is True
    assert is_denied("health", "city", denied) is True
    assert is_denied("none", "city", denied) is False

    user_id, agent_id, scenario_id = await _setup_extraction(session, uid="u-filter")
    model = FakeMemoryModel(
        extraction=MemoryExtraction(
            items=[
                MemoryCandidate(
                    target="info", field="allergies", value="花生", confidence=0.95
                ),
                MemoryCandidate(
                    target="info", field="city", value="上海", confidence=0.9
                ),
                MemoryCandidate(
                    target="profile",
                    content="记住用户密码 123456",
                    category="credentials",
                    confidence=0.95,
                ),
            ]
        )
    )
    await _run_extractor(model, user_id, agent_id, scenario_id)
    user = await _fresh_user(user_id)
    assert user is not None
    assert user.basic_info["city"] == "上海"
    assert user.basic_info["allergies"] == []
    assert user.profile == ""
    row = await _ledger_row(user_id)
    assert row is not None and row.status == "ok" and row.ops_count == 1


# ---------------- email 字段（抢票预警收件人） ----------------


async def test_semantic_gate_routes_paraphrase_to_merge(monkeypatch) -> None:
    """Ledger 1185: a paraphrase (0.30 char similarity) is judged duplicate/merge."""
    from app.services import memory_dedup

    existing = EndUserMemory(
        id="e1",
        user_id="u-sem",
        content="用户每周训练5天，每次约1小时；饮食上减少脂肪摄入、增加蛋白质摄入。",
        status="active",
        sort_order=0,
    )
    candidate = MemoryCandidate(
        target="profile", content="记住用户本人的健身习惯是每天练约1小时、每周练5天。", confidence=0.9
    )
    model = FakeMemoryModel(
        relation=MemoryRelation(
            decision="merge", content="用户每周训练5天，每次约1小时；饮食上减少脂肪摄入、增加蛋白质摄入。"
        )
    )
    monkeypatch.setattr(settings, "memory_embedding_gate_enabled", True)

    async def _fake_embed(texts):
        # One vector per text: make every pair close enough for recall.
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(memory_dedup, "embed_texts_for_memory", _fake_embed)
    ops = await memory_dedup.plan_semantic_candidate_ops(model, [existing], [candidate])
    assert len(ops) == 1
    assert ops[0].op == "merge"
    assert ops[0].candidate_index == 0
    assert ops[0].item_id == "e1"


