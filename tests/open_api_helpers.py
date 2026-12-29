from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from httpx import ASGITransport, AsyncClient

from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.main import app
from app.services.auth import AuthService
from app.services.chat import ChatResult, PreparedRun
from app.services.sessions import SessionRepository

ALL_OPERATIONS = [
    "openCreateAgentReply",
    "openStreamAgentReply",
    "openStartAgentRun",
    "openGetAgentRun",
    "openStreamAgentRunEvents",
    "openCancelAgentRun",
    "openUploadAgentAttachment",
    "openSignFileUrls",
    "openListAgents",
    "openListAgentRoles",
    "openListUserSessions",
    "openListSessionMessages",
    "openDeleteUserSession",
    "openRenameUserSession",
    "openPinUserSession",
    "openBatchDeleteUserSessions",
    "openGetUserMemory",
    "openDeleteUserMemoryInfo",
    "openDeleteUserProfileMemory",
    "openClearUserMemory",
    "openInitEnterprise",
    "openListUserEnterprises",
    "openBindUserEnterprise",
    "openUnbindUserEnterprise",
    "openChatWebSocket",
    "openResolveUser",
    "openSendTicketEmail",
    "openInsertSessionMessage",
    "openRevealVaultValues",
    "openListScheduledTasks",
    "openGetScheduledTask",
    "openPatchScheduledTask",
    "openListScheduledTaskResults",
    "openGetScheduledTaskResult",
    "openReadScheduledTaskResults",
    "openReadScheduledTaskResult",
    "openStreamScheduledTaskEvents",
    "openPollSessionMessages",
    "openAckSessionMessages",
    "openStreamSessionEvents",
    "openCollabListDevices",
    "openCollabGetState",
    "openCollabCreateSession",
    "openCollabSendMessage",
    "openCollabGetSessionHistory",
    "openCollabDeleteSession",
    "openCollabRenameSession",
    "openCollabPinSession",
    "openCollabArchiveSession",
    "openCollabMarkSessionRead",
    "openCollabListModels",
    "openCollabGetCommand",
    "openCollabRequestArtifact",
    "openCollabHeartbeat",
    "openCollabStreamEvents",
]


@asynccontextmanager
async def api_client():
    async with SessionLocal() as session:
        await AuthService(session).ensure_admin()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def login(client: AsyncClient) -> dict[str, str]:
    response = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def create_agent_and_scenario(
    client: AsyncClient, headers: dict[str, str], suffix: str = "a"
) -> tuple[str, str]:
    agent = await client.post(
        "/api/agents",
        headers=headers,
        json={"name": f"open-agent-{suffix}", "system_prompt": "你是测试助手"},
    )
    assert agent.status_code == 200, agent.text
    agent_id = agent.json()["id"]
    scenario = await client.post(
        "/api/scenarios",
        headers=headers,
        json={"agent_id": agent_id, "name": f"open-role-{suffix}"},
    )
    assert scenario.status_code == 200, scenario.text
    return agent_id, scenario.json()["id"]


async def create_key(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    agent_ids: list[str],
    scenario_ids: list[str],
    operations: list[str] | None = None,
    name: str = "test-key",
    can_control_reasoning: bool = False,
) -> dict:
    response = await client.post(
        "/api/api-keys",
        headers=headers,
        json={
            "name": name,
            "allowed_operations": operations or ALL_OPERATIONS,
            "allowed_agent_ids": agent_ids,
            "allowed_scenario_ids": scenario_ids,
            "can_control_reasoning": can_control_reasoning,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def key_headers(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


async def _noop_emit(*_args, **_kwargs) -> None:
    return None


class StubChatService:
    """Records a turn without touching the six-stage pipeline or a real LLM."""

    delay = 0.0
    last_prepared: PreparedRun | None = None

    def __init__(self, session, emit=None, emit_sync=None, **_kwargs) -> None:
        self.session = session
        self.emit_fn = emit or _noop_emit
        self.emit_sync = emit_sync or (lambda *_args, **_kwargs: None)

    async def emit(self, event: str, data: dict) -> None:
        await self.emit_fn(event, data)

    async def prepare(
        self,
        *,
        agent_id: str,
        message: str,
        scenario_id: str = "",
        session_id: str = "",
        user_id: str = "",
        external_user_id: str = "",
        api_key_id: str = "",
        reasoning_level: str = "",
        attachments: list[dict[str, Any]] | None = None,
        enterprise_id: str = "",
        auto_enterprise_name: str = "",
        replace_user_message_id: int | None = None,
    ) -> PreparedRun:
        repo = SessionRepository(self.session)
        if session_id:
            chat_session = await repo.get(session_id)
            running = await repo.running_run(chat_session.id)
            if running is not None:
                raise ServiceError(
                    f"上一轮仍在执行（run {running.public_id}）", 409
                )
        else:
            if replace_user_message_id is not None:
                raise ServiceError("replaceMessageId 只能用于已有会话", 400)
            chat_session = await repo.create(
                agent_id=agent_id,
                scenario_id=scenario_id or None,
                title=message[:50],
                user_id=user_id,
                api_key_id=api_key_id or None,
                external_user_id=external_user_id,
            )
        if replace_user_message_id is not None:
            user_message = await repo.replace_last_user_message(
                chat_session.id,
                replace_user_message_id,
                message,
                attachments=attachments or None,
            )
        else:
            user_message = await repo.append_message(
                chat_session.id, "user", message, attachments=attachments or None
            )
        run = await repo.create_run(
            session_id=chat_session.id,
            user_message_id=user_message.id,
            scenario_id=scenario_id or None,
            request_id="req-stub",
        )
        await self.session.commit()
        prepared = PreparedRun(
            run_pk=run.id,
            run_public_id=run.public_id,
            session_id=chat_session.id,
            agent_id=agent_id,
            scenario_id=scenario_id,
            user_id=user_id,
            user_created=False,
            user_message_id=user_message.id,
            message=message,
            external_user_id=external_user_id,
            api_key_id=api_key_id,
            request_id="req-stub",
            trace_id="",
            reasoning_level=reasoning_level,
            attachments=tuple(attachments or ()),
            enterprise_id=enterprise_id,
        )
        type(self).last_prepared = prepared
        return prepared

    async def execute(self, prepared: PreparedRun) -> ChatResult:
        if self.delay:
            await asyncio.sleep(self.delay)
        repo = SessionRepository(self.session)
        chat_session = await repo.get(prepared.session_id)
        await self.emit(
            "status",
            {
                "stage": "context",
                "message": "已加载上下文",
                "session_id": chat_session.id,
                "scenario": "测试场景",
            },
        )
        await self.emit(
            "delta",
            {
                "text": "你",
                "segment_id": "seg-0-stub",
                "intent_type": "chat",
                "index": 0,
            },
        )
        await self.emit(
            "message",
            {
                "session_id": chat_session.id,
                "content": "你好",
                "segment_id": "seg-0-stub",
                "intent_type": "chat",
                "action": "reply",
                "suggested_reply": "",
            },
        )
        assistant = await repo.append_message(chat_session.id, "assistant", "你好")
        await repo.touch(chat_session.id)
        run = await repo.get_run(prepared.run_pk)
        if run is not None:
            run.status = "done"
            run.action = "reply"
            run.pipeline = "stub"
            run.message_id = assistant.id
            run.duration_ms = 5
        await self.session.commit()
        return ChatResult(
            session_id=chat_session.id,
            user_id=prepared.user_id,
            user_created=False,
            message_ids=[assistant.id],
            reply="你好",
            action="reply",
            segments=[
                {
                    "segment_id": "seg-0-stub",
                    "intent_type": "chat",
                    "action": "reply",
                    "reply": "你好",
                    "suggested_reply": "",
                }
            ],
            duration_ms=5,
            scenario_id=prepared.scenario_id,
            pipeline="stub",
            request_id=prepared.request_id,
            usage={
                "llm_calls": 1,
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
                "amount": 0,
                "currency": "CNY",
                "fallback_calls": 0,
                "missing_usage_calls": 0,
            },
        )

    async def run(
        self,
        *,
        agent_id: str,
        message: str,
        scenario_id: str = "",
        session_id: str = "",
        user_id: str = "",
        external_user_id: str = "",
        api_key_id: str = "",
        attachments: list[dict[str, Any]] | None = None,
    ) -> ChatResult:
        prepared = await self.prepare(
            agent_id=agent_id,
            message=message,
            scenario_id=scenario_id,
            session_id=session_id,
            user_id=user_id,
            external_user_id=external_user_id,
            api_key_id=api_key_id,
            attachments=attachments,
        )
        return await self.execute(prepared)