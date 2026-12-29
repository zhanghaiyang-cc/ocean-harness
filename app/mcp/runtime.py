"""Request-scoped database session for MCP tool handlers.

Tool handlers only receive an arguments dict (MCP contract). Handlers that need
storage read the current session from this context variable, which the executor
sets around every call. This keeps handlers protocol-shaped while avoiding
module-level globals.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

_current_session: ContextVar[AsyncSession | None] = ContextVar("mcp_session", default=None)


@contextmanager
def use_session(session: AsyncSession | None) -> Iterator[None]:
    token = _current_session.set(session)
    try:
        yield
    finally:
        _current_session.reset(token)


def current_session() -> AsyncSession | None:
    return _current_session.get()


def require_session() -> AsyncSession:
    session = _current_session.get()
    if session is None:
        raise RuntimeError("MCP tool requires a request-scoped database session")
    return session


@dataclass(frozen=True, slots=True)
class RequestActor:
    user_id: str = ""
    session_id: str = ""
    source: str = "session"
    api_key_id: str = ""
    agent_id: str = ""
    scenario_id: str = ""
    message_id: int | None = None
    user_message: str = ""
    execution_mode: str = "chat"


_current_actor: ContextVar[RequestActor | None] = ContextVar("mcp_actor", default=None)


@contextmanager
def use_actor(actor: RequestActor | None) -> Iterator[None]:
    token = _current_actor.set(actor)
    try:
        yield
    finally:
        _current_actor.reset(token)


def current_actor() -> RequestActor | None:
    return _current_actor.get()


# Nested scenario-tool call depth. ``chat_runs._spawn`` uses ``asyncio.create_task``,
# which copies the caller's context, so a child run inherits the depth set here.
_nested_depth: ContextVar[int] = ContextVar("mcp_nested_depth", default=0)


@contextmanager
def use_nested_depth(depth: int) -> Iterator[None]:
    token = _nested_depth.set(depth)
    try:
        yield
    finally:
        _nested_depth.reset(token)


def current_nested_depth() -> int:
    return _nested_depth.get()


_a2a_projection: ContextVar[Callable[[dict[str, Any]], None] | None] = ContextVar(
    "mcp_a2a_projection", default=None
)


@contextmanager
def use_a2a_projection(fn: Callable[[dict[str, Any]], None] | None) -> Iterator[None]:
    token = _a2a_projection.set(fn)
    try:
        yield
    finally:
        _a2a_projection.reset(token)


def current_a2a_projection() -> Callable[[dict[str, Any]], None] | None:
    return _a2a_projection.get()
