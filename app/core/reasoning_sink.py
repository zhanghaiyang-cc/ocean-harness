"""Request-scoped sink for model reasoning text.

The LLM layer reports reasoning here; the pipeline decides whether the turn is
allowed to expose it. Kept in ``core`` so ``core.llm`` never imports pipeline
modules.
"""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar, Token

ReasoningSink = Callable[[str, str], None]

_sink: ContextVar[ReasoningSink | None] = ContextVar("oh_reasoning_sink", default=None)


def install_reasoning_sink(sink: ReasoningSink) -> Token[ReasoningSink | None]:
    return _sink.set(sink)


def reset_reasoning_sink(token: Token[ReasoningSink | None]) -> None:
    _sink.reset(token)


def report_reasoning(call_point: str, text: str) -> None:
    sink = _sink.get()
    if sink is None or not text:
        return
    try:
        sink(call_point, text)
    except Exception:  # noqa: BLE001 - observability must never break generation
        pass