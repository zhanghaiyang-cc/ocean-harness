from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Any])


def ws_doc(**kwargs: Any) -> Callable[[F], F]:
    def decorator(func: F) -> F:
        func.__oh_ws_doc__ = kwargs  # type: ignore[attr-defined]
        return func

    return decorator