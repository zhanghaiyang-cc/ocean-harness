#!/usr/bin/env python3
"""为评测集生成 Open API Key，并写出 evals/.env.eval。

前置：服务已启动、已执行 `uv run python -m app.scripts.init_db --seed`。

    uv run python evals/bootstrap.py --admin-password admin123

默认复用种子 Agent「Ocean 通用助手」和场景「运营助手」。
不会打印完整 API Key；密钥只写入已 gitignore 的 .env.eval（权限 600）。
"""

from __future__ import annotations

import argparse
import getpass
import os
from pathlib import Path

import httpx

OPERATIONS = [
    "openCreateAgentReply",
    "openStreamAgentReply",
    "openListAgents",
    "openListAgentRoles",
    "openListUserSessions",
    "openListSessionMessages",
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.environ.get("OH_EVAL_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--admin-user", default=os.environ.get("OH_EVAL_ADMIN_USER", "admin"))
    parser.add_argument("--admin-password", default=os.environ.get("OH_EVAL_ADMIN_PASSWORD", ""))
    parser.add_argument(
        "--admin-password-file",
        default=os.environ.get("OH_EVAL_ADMIN_PASSWORD_FILE", ""),
        help="从文件读取管理员密码，避免出现在命令历史里",
    )
    parser.add_argument(
        "--prompt-password",
        action="store_true",
        help="在终端隐藏输入管理员密码；密码只留在内存，不落盘",
    )
    parser.add_argument("--agent-name", default="Ocean 通用助手")
    parser.add_argument("--scenario-name", default="运营助手")
    parser.add_argument("--user-id", default="eval-user")
    parser.add_argument("--key-name", default="eval-harness")
    parser.add_argument("--out", type=Path, default=Path(__file__).with_name(".env.eval"))
    parser.add_argument("--force", action="store_true", help="覆盖已存在的 .env.eval")
    args = parser.parse_args()

    if args.prompt_password:
        args.admin_password = getpass.getpass("管理员密码（不回显）: ")
    elif not args.admin_password and not args.admin_password_file:
        default_creds = Path(__file__).with_name(".admin.creds")
        if default_creds.exists():
            args.admin_password_file = str(default_creds)
    if args.admin_password_file:
        try:
            args.admin_password = Path(args.admin_password_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            parser.error(f"读取密码文件失败：{exc}")
    if not args.admin_password:
        parser.error("缺少 --admin-password / --admin-password-file（或环境变量 OH_EVAL_ADMIN_PASSWORD）")
    if args.out.exists() and not args.force:
        parser.error(f"{args.out} 已存在；确认要覆盖请加 --force")

    base = args.base_url.rstrip("/")
    with httpx.Client(base_url=base, timeout=30, trust_env=False) as client:
        login = client.post(
            "/api/auth/login",
            json={"username": args.admin_user, "password": args.admin_password},
        )
        if login.status_code != 200:
            raise SystemExit(f"登录失败：HTTP {login.status_code} {login.text[:200]}")
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        access_token = login.json().get("access_token", "")

        agents = client.get("/api/agents", headers=headers).json().get("items") or []
        agent = next((item for item in agents if item.get("name") == args.agent_name), None)
        if agent is None:
            names = ", ".join(item.get("name", "") for item in agents[:10])
            raise SystemExit(f"找不到 Agent「{args.agent_name}」；现有：{names}")

        scenarios = (
            client.get("/api/scenarios", headers=headers, params={"agent_id": agent["id"]})
            .json()
            .get("items")
            or []
        )
        scenario = next(
            (item for item in scenarios if item.get("name") == args.scenario_name), None
        )
        if scenario is None:
            names = ", ".join(item.get("name", "") for item in scenarios[:10])
            raise SystemExit(
                f"场景「{args.scenario_name}」不存在；现有：{names or '无'}。"
                "先运行 init_db --seed，或指定 --scenario-name"
            )

        created = client.post(
            "/api/api-keys",
            headers=headers,
            json={
                "name": args.key_name,
                "allowed_operations": OPERATIONS,
                "allowed_agent_ids": [agent["id"]],
                "allowed_scenario_ids": [scenario["id"]],
            },
        )
        if created.status_code != 200:
            raise SystemExit(f"创建 API Key 失败：HTTP {created.status_code} {created.text[:200]}")
        key_payload = created.json()

    lines = [
        f"OH_EVAL_BASE_URL={base}",
        f"OH_EVAL_API_KEY={key_payload['key']}",
        f"OH_EVAL_AGENT_ID={agent['id']}",
        f"OH_EVAL_ROLE_ID={scenario['id']}",
        f"OH_EVAL_USER_ID={args.user_id}",
        "# 管理员短期 token（默认 12 小时），供 adapter 读取 route_trace；跑完可删除本文件",
        f"OH_EVAL_ADMIN_TOKEN={access_token}",
    ]
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    args.out.chmod(0o600)

    print(f"已写入 {args.out}")
    print(f"Agent: {agent['name']} ({agent['id']})")
    print(f"场景 : {scenario['name']} ({scenario['id']})")
    print(f"Key  : {key_payload.get('key_prefix', '')}…（完整值仅写入 {args.out}）")
    print("已同时写入 12 小时管理员 token（OH_EVAL_ADMIN_TOKEN），供 adapter 读取 route_trace。")
    print("密码没有落盘；跑完评测可删除 .env.eval。")


if __name__ == "__main__":
    main()
