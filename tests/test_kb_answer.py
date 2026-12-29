from __future__ import annotations

from app.models.knowledge import KnowledgeBase
from app.services.kb_answer import MISSING_ANSWER, summarize
from app.services.kb_models import KbModel


class FakeResponse:
    def __init__(self, content: str) -> None:
        self.content = content


class FakeModel:
    def __init__(self, *, answer: str = "", error: Exception | None = None) -> None:
        self.answer = answer
        self.error = error
        self.calls: list[list] = []

    async def ainvoke(self, messages):
        self.calls.append(messages)
        if self.error is not None:
            raise self.error
        return FakeResponse(self.answer)


def _kb(*, llm: bool = True) -> KnowledgeBase:
    return KnowledgeBase(
        id="kb-1",
        name="退款知识库",
        tool_id="kb_test",
        index_uid="idx",
        llm_provider_key="llm-a" if llm else "",
        llm_model_name="qwen-plus" if llm else "",
    )


def _items() -> list[dict]:
    return [
        {
            "content": "签收后 7 天内支持无理由退款。",
            "file_id": "file-1",
            "file_name": "退款政策.pdf",
            "chunk_index": 0,
            "rank": 1,
        }
    ]


async def _patch_model(monkeypatch, model: FakeModel) -> None:
    async def fake_resolve(*_args, **_kwargs):
        return KbModel(
            provider_key="llm-a",
            model_type="task",
            base_url="http://x/v1",
            api_key="k",
            model_name="qwen-plus",
            input_price_micro=1_000_000,
            output_price_micro=2_000_000,
        )

    monkeypatch.setattr("app.services.kb_answer.resolve_kb_model", fake_resolve)
    monkeypatch.setattr(
        "app.services.kb_answer.get_direct_chat_model", lambda **_kwargs: model
    )


async def test_zero_hit_returns_fixed_answer_without_calling_llm(monkeypatch) -> None:
    model = FakeModel(answer="不应被调用")
    await _patch_model(monkeypatch, model)

    result = await summarize(None, _kb(), "退款多久", [])

    assert result["answer"] == MISSING_ANSWER
    assert result["answer_missing"] is True
    assert model.calls == []


async def test_summary_prompt_only_contains_retrieved_chunks(monkeypatch) -> None:
    model = FakeModel(answer="签收后 7 天内可以无理由退款 [退款政策.pdf #0]。")
    await _patch_model(monkeypatch, model)

    result = await summarize(None, _kb(), "退款多久", _items())

    assert result["answer_missing"] is False
    assert result["answer_fallback"] is False
    assert result["llm_model"] == "qwen-plus"
    prompt = str(model.calls[0][1].content)
    assert "退款多久" in prompt
    assert "[退款政策.pdf #0]" in prompt
    assert "签收后 7 天内支持无理由退款。" in prompt
    system_prompt = str(model.calls[0][0].content)
    assert "引用片段时使用" not in system_prompt
    assert "不要输出 [文件名 #切片序号] 之类的引用标记或来源标注" in system_prompt


async def test_summary_failure_falls_back(monkeypatch) -> None:
    model = FakeModel(error=RuntimeError("upstream 502"))
    await _patch_model(monkeypatch, model)

    result = await summarize(None, _kb(), "退款多久", _items())

    assert result["answer"] == ""
    assert result["answer_fallback"] is True
    assert result["answer_missing"] is False
    assert "502" in result["answer_error"]


