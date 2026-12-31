import asyncio
import os
import tempfile

os.environ.setdefault("OH_USER_ID_HASH_SECRET", "test-only-secret-32-bytes-minimum")
# Existing suites exercise the pre-device account flow; new tests flip the switch.
os.environ["OH_ACCOUNT_LEGACY_CLIENTS_UPGRADE_REQUIRED"] = "false"

_TEST_DB_PATH = os.path.join(
    tempfile.gettempdir(), f"ocean_harness_test_{os.getpid()}.db"
)
os.environ["OH_DATABASE_URL"] = f"sqlite+aiosqlite:///{_TEST_DB_PATH}"
os.environ["OH_KB_STORAGE_DIR"] = os.path.join(tempfile.gettempdir(), "ocean_harness_kb_test_files")
os.environ["OH_LLM_API_KEY"] = "test-key"
os.environ["OH_LLM_MODEL"] = "test-model"
os.environ["OH_ADMIN_USERNAME"] = "admin"
os.environ["OH_ADMIN_PASSWORD"] = "admin123"
os.environ["OH_JWT_SECRET"] = "test-secret-that-is-at-least-32-bytes-long"
# Keep existing suites from spawning real memory extraction in the background.
os.environ.setdefault("OH_MEMORY_EXTRACTION_ENABLED", "false")
# Session task state is opt-in per test; its extractor also calls a real model.
os.environ.setdefault("OH_STATE_ENABLED", "false")

import pytest_asyncio  # noqa: E402
from sqlalchemy import event  # noqa: E402

import app.mcp.a2a_tools as a2a_tools  # noqa: E402
import app.mcp.agent_scenario_tools as agent_scenario_tools  # noqa: E402
import app.mcp.ext_tools as ext_tools  # noqa: E402
import app.mcp.kb_tools as kb_tools  # noqa: E402
import app.mcp.result_modes as result_modes  # noqa: E402
import app.models  # noqa: E402,F401 - register every table before create_all
from app.core import llm_registry, model_prices  # noqa: E402
from app.core.database import SessionLocal, engine  # noqa: E402
from app.models.base import Base  # noqa: E402
from app.services import (  # noqa: E402
    api_request_log,
    chat_runs,
    memory_tasks,
)
from app.services.llm_config import LlmConfigService  # noqa: E402


@event.listens_for(engine.sync_engine, "connect")
def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


async def _load_llm_snapshot():
    async with SessionLocal() as session:
        return await LlmConfigService(session).load_snapshot()


async def _cancel_stray_tasks() -> None:
    """Cancel fire-and-forget tasks (e.g. ``touch_last_used``) that open their own
    sessions. Left pending, they hold the shared SQLite file's write lock while
    the next test's fixture runs drop_all/create_all -> "database is locked"."""
    current = asyncio.current_task()
    stray = [task for task in asyncio.all_tasks() if task is not current and not task.done()]
    if not stray:
        return
    for task in stray:
        task.cancel()
    await asyncio.gather(*stray, return_exceptions=True)


@pytest_asyncio.fixture(autouse=True)
async def prepared_db():
    from app.services import usage_alerts

    usage_alerts._test_email_last_sent.clear()
    api_request_log.reset_for_tests()
    llm_registry.reset_state_for_tests()
    model_prices.reset_state_for_tests()
    kb_tools.reset_state_for_tests()
    ext_tools.reset_state_for_tests()
    agent_scenario_tools.reset_state_for_tests()
    a2a_tools.reset_state_for_tests()
    result_modes.reset_state_for_tests()
    await engine.dispose()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()
    llm_registry.configure(_load_llm_snapshot)
    yield
    llm_registry.reset_state_for_tests()
    model_prices.reset_state_for_tests()
    kb_tools.reset_state_for_tests()
    ext_tools.reset_state_for_tests()
    agent_scenario_tools.reset_state_for_tests()
    a2a_tools.reset_state_for_tests()
    result_modes.reset_state_for_tests()
    await memory_tasks.drain()
    await chat_runs.drain()
    await _cancel_stray_tasks()
    await engine.dispose()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture
async def session():
    async with SessionLocal() as db:
        yield db


def ext_row_from_hub(tool, *, server_name: str = "OH Hub") -> ext_tools.ExtToolRow:
    """Build an ext row the way _store_tools would after probing the Hub."""
    oh = dict((tool.meta or {}).get("oh") or {})
    annotations = {"readOnlyHint": bool(tool.annotations.read_only_hint)}
    annotations.update(oh)
    slug = "test"
    return ext_tools.ExtToolRow(
        tool_id=ext_tools.build_tool_id(slug, tool.name),
        server_id="server-test",
        server_name=server_name,
        remote_name=tool.name,
        title=tool.title or tool.name,
        description=tool.description or "",
        base_url="http://127.0.0.1:8090/mcp",
        input_schema=dict(tool.parameters or {}),
        annotations=annotations,
    )


async def install_ext_definitions(rows: list) -> None:
    async def loader():
        return rows

    ext_tools.configure(loader)
    await ext_tools.refresh()

