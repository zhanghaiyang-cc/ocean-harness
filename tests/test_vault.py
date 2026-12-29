"""敏感信息 vault：加密、识别、去重、权限、接口。"""

import json
import re
import secrets
from uuid import uuid4

import pytest

from app.core.config import settings
from app.models.end_user import EndUser
from app.models.session import ChatSession
from app.services import vault


@pytest.fixture
def field_key(tmp_path, monkeypatch):
    key_file = tmp_path / "key.txt"
    key_file.write_text(secrets.token_hex(32), encoding="utf-8")
    monkeypatch.setattr(settings, "field_key_path", str(key_file))
    return key_file


def _token(vault_id: str, sort: str = "IDCARD") -> str:
    return f"<{sort}:{vault_id}>"


def _vault_id(text: str) -> str:
    match = re.search(r"<(?:IDCARD|PHONENUM):([0-9A-HJKMNP-TV-Z]{26})>", text)
    assert match, text
    return match.group(1)


async def _make_user(session, key_id: str, ref: str) -> EndUser:
    user = EndUser(id="x_" + uuid4().hex, external_ref=ref, api_key_id=key_id)
    session.add(user)
    await session.flush()
    return user


async def _make_agent(session, name: str):
    from app.models.agent import Agent

    agent = Agent(name=name)
    session.add(agent)
    await session.flush()
    return agent


# ---------------- 基础 ----------------


def test_encrypt_roundtrip_and_aad(field_key):
    cipher = vault.encrypt_value("IDCARD", "110101199003077758")
    assert cipher.startswith("v1.")
    assert vault.decrypt_value("IDCARD", cipher) == "110101199003077758"
    with pytest.raises(vault.VaultDecryptError):
        vault.decrypt_value("PHONENUM", cipher)


def test_mask_formats():
    assert vault.mask_value("IDCARD", "413026123412120319") == "4130**********0319"
    assert vault.mask_value("PHONENUM", "13800138000") == "138****8000"


def test_detect_sensitive_rules():
    found = vault.detect_sensitive("身份证 110101199003077758 手机 13800138000")
    assert ("IDCARD", "110101199003077758") in [(sort, value) for _, _, sort, value in found]
    assert ("PHONENUM", "13800138000") in [(sort, value) for _, _, sort, value in found]
    # 校验位不合法不识别
    assert vault.detect_sensitive("413026123412120319") == []
    # 18 位串内部不误判手机号
    assert [sort for _, _, sort, _ in vault.detect_sensitive("110101199003077758")] == ["IDCARD"]


# ---------------- 去重与 token ----------------


# ---------------- 揭示 ----------------


# ---------------- 开放接口 ----------------


# ---------------- 工具执行边界 ----------------
async def test_executor_tokenizes_trace_and_resolves_call(session, field_key, monkeypatch):
    from app.mcp.registry import MCP_TOOLS
    from app.services.executor import McpToolExecutor

    user = await _make_user(session, "k1", "ext-tool")
    agent = await _make_agent(session, "vault-tool-agent")
    chat = ChatSession(agent_id=agent.id, user_id=user.id, api_key_id="k1")
    session.add(chat)
    await session.flush()
    token = await vault.tokenize_text(
        session, "110101199003077758", owner_id=user.id, api_key_id="k1"
    )
    seen = {}

    async def fake_execute(tool_name, arguments):
        seen.update(arguments)
        return {
            "content": [{"type": "text", "text": "证件 110101199003077758"}],
            "structuredContent": {"id_number": "110101199003077758"},
            "isError": False,
        }

    monkeypatch.setattr(MCP_TOOLS, "execute", fake_execute)
    executor = McpToolExecutor(
        session=session, actor_user_id=user.id, actor_session_id=chat.id
    )
    result = await executor.execute_with_arguments(
        {"name": "echo", "description": "echo", "inputSchema": {"type": "object"}},
        {"id_number": token},
        selected_tool={"tool_name": "echo", "reason": "test"},
    )
    assert seen["id_number"] == "110101199003077758"
    assert result["arguments"]["id_number"].startswith("<IDCARD:")
    assert _vault_id(result["content"]) == _vault_id(token)
    assert result["structured_content"]["id_number"].startswith("<IDCARD:")
    assert "110101199003077758" not in json.dumps(result, ensure_ascii=False)


# ---------------- 引用注入 ----------------


