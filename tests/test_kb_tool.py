from __future__ import annotations

import app.mcp.kb_tools as kb_tools
from app.mcp.registry import MCP_TOOLS
from app.mcp.runtime import use_session
from app.models.knowledge import KnowledgeBase
from app.services.knowledge import KnowledgeService, RetrievalResult

TOOL_ID = "kb_ab12cd34"


def _row(top_k: int = 5, *, use_llm: bool = False) -> kb_tools.KbToolRow:
    return kb_tools.KbToolRow(
        id="kb-1",
        name="harness问答知识库",
        description="",
        tool_id=TOOL_ID,
        index_uid=f"ocean_harness_{TOOL_ID}",
        top_k=top_k,
        use_llm=use_llm,
    )


def _kb(*, llm: bool = False) -> KnowledgeBase:
    return KnowledgeBase(
        id="kb-1",
        name="harness问答知识库",
        tool_id=TOOL_ID,
        index_uid=f"ocean_harness_{TOOL_ID}",
        llm_provider_key="llm-a" if llm else "",
        llm_model_name="qwen-plus" if llm else "",
    )


async def _configure(rows: list[kb_tools.KbToolRow]) -> None:
    async def loader() -> list[kb_tools.KbToolRow]:
        return rows

    kb_tools.configure(loader)
    await kb_tools.refresh()


async def test_kb_tool_derived_from_active_base() -> None:
    await _configure([_row()])
    definition = MCP_TOOLS.get_definition(TOOL_ID)
    assert definition is not None
    assert definition.title == "harness问答知识库"
    assert definition.input_schema["required"] == ["query"]


async def test_disabled_base_tool_disappears() -> None:
    await _configure([_row()])
    assert MCP_TOOLS.get_definition(TOOL_ID) is not None
    await _configure([])
    assert MCP_TOOLS.get_definition(TOOL_ID) is None


async def test_kb_tool_search_returns_reference_envelope(
    session, monkeypatch
) -> None:
    await _configure([_row()])
    definition = MCP_TOOLS.get_definition(TOOL_ID)
    assert definition is not None
    assert definition.result_mode == "reference"

    async def fake_get_base(self, kb_id: str) -> KnowledgeBase:
        return _kb()

    async def fake_retrieve(
        self, kb_id: str, query: str, limit: int, *, semantic_ratio: float | None = None
    ) -> RetrievalResult:
        return RetrievalResult(
            items=[
                {
                    "content": "签收后 7 天内支持无理由退款。",
                    "file_id": "file-1",
                    "file_name": "退款政策.pdf",
                    "chunk_index": 0,
                    "score": 0.93,
                    "retrieval_score": 0.93,
                    "rerank_score": None,
                    "rank": 1,
                    "original_rank": 1,
                }
            ],
            rerank={"configured": False, "applied": False},
        )

    monkeypatch.setattr(KnowledgeService, "get_base", fake_get_base)
    monkeypatch.setattr(KnowledgeService, "retrieve", fake_retrieve)
    with use_session(session):
        envelope = await definition.handler({"query": "退款"})
    assert envelope["isError"] is False
    assert envelope["structuredContent"]["usable"] is True
    assert "退款政策.pdf" in envelope["content"][0]["text"]


async def test_kb_tool_limit_defaults_to_base_top_k(session, monkeypatch) -> None:
    calls: list[int] = []

    async def fake_get_base(self, kb_id: str) -> KnowledgeBase:
        return _kb()

    async def fake_retrieve(
        self, kb_id: str, query: str, limit: int, *, semantic_ratio: float | None = None
    ) -> RetrievalResult:
        calls.append(limit)
        return RetrievalResult(items=[], rerank={})

    monkeypatch.setattr(KnowledgeService, "get_base", fake_get_base)
    monkeypatch.setattr(KnowledgeService, "retrieve", fake_retrieve)
    await _configure([_row(top_k=8)])
    definition = MCP_TOOLS.get_definition(TOOL_ID)
    assert definition is not None
    assert definition.input_schema["properties"]["limit"]["default"] == 8

    with use_session(session):
        await definition.handler({"query": "退款"})
        await definition.handler({"query": "退款", "limit": 30})
    assert calls == [8, 10]


async def test_kb_tool_llm_mode_defaults_to_reference(session, monkeypatch) -> None:
    await _configure([_row(use_llm=True)])
    definition = MCP_TOOLS.get_definition(TOOL_ID)
    assert definition is not None
    assert definition.result_mode == "reference"

    async def fake_get_base(self, kb_id: str) -> KnowledgeBase:
        return _kb(llm=True)

    async def fake_retrieve(
        self, kb_id: str, query: str, limit: int, *, semantic_ratio: float | None = None
    ) -> RetrievalResult:
        return RetrievalResult(
            items=[
                {
                    "content": "签收后 7 天内支持无理由退款。",
                    "file_id": "file-1",
                    "file_name": "退款政策.pdf",
                    "chunk_index": 0,
                    "score": 0.93,
                    "retrieval_score": 0.93,
                    "rerank_score": None,
                    "rank": 1,
                    "original_rank": 1,
                }
            ],
            rerank={"configured": False, "applied": False},
        )

    async def fake_summarize(*_args, **_kwargs):
        return {
            "answer": "签收后 7 天内可以无理由退款。",
            "answer_missing": False,
            "answer_fallback": False,
            "answer_error": "",
            "llm_model": "qwen-plus",
        }

    monkeypatch.setattr(KnowledgeService, "get_base", fake_get_base)
    monkeypatch.setattr(KnowledgeService, "retrieve", fake_retrieve)
    monkeypatch.setattr("app.services.kb_answer.summarize", fake_summarize)
    with use_session(session):
        envelope = await definition.handler({"query": "退款"})
    assert envelope["content"][0]["text"] == "签收后 7 天内可以无理由退款。"
    assert envelope["structuredContent"]["items"]
    assert envelope["structuredContent"]["answer_fallback"] is False


async def test_kb_tool_llm_mode_zero_hit_is_usable(session, monkeypatch) -> None:
    await _configure([_row(use_llm=True)])
    definition = MCP_TOOLS.get_definition(TOOL_ID)
    assert definition is not None

    async def fake_get_base(self, kb_id: str) -> KnowledgeBase:
        return _kb(llm=True)

    async def fake_retrieve(
        self, kb_id: str, query: str, limit: int, *, semantic_ratio: float | None = None
    ) -> RetrievalResult:
        return RetrievalResult(items=[], rerank={"configured": False, "applied": False})

    async def fake_summarize(*_args, **_kwargs):
        return {
            "answer": "当前知识库缺少这部分的信息",
            "answer_missing": True,
            "answer_fallback": False,
            "answer_error": "",
            "llm_model": "qwen-plus",
        }

    monkeypatch.setattr(KnowledgeService, "get_base", fake_get_base)
    monkeypatch.setattr(KnowledgeService, "retrieve", fake_retrieve)
    monkeypatch.setattr("app.services.kb_answer.summarize", fake_summarize)
    with use_session(session):
        envelope = await definition.handler({"query": "退款"})
    assert envelope["structuredContent"]["usable"] is True
    assert envelope["content"][0]["text"] == "当前知识库缺少这部分的信息"