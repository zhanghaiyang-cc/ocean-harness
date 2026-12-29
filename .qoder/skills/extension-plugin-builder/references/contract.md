# 扩展插件包契约（与宿主 ocean_harness@40a5627 对齐）

宿主侧真相源：`app/tenant_plugins/scanner.py`（校验）、`sdk.py`（契约）、`rules_engine.py`（规则语义）。
本文档与 `scripts/plugin_check.py` 是其离线镜像；宿主升级 CORE_VERSION 主版本时须同步本 skill。

## 1. 包形态

- zip 内**只允许平铺文件**，禁止子目录（member 名含 `/` 即拒）。
- 限额：zip ≤2MB；单文件 ≤256KB；文件数 ≤20；全部 UTF-8 文本。
- 两种形态：
  - 代码包：`manifest.yaml` + 若干 `.py`（entry 必填）+ 可选 `rules.yaml`。
  - 纯 rules 包：`manifest.yaml` + `rules.yaml`（0 个 .py，entry 必须省略）。
- 落盘结构（宿主侧，开发者不直接操作）：`data/tenant_plugins/<agent_id>/<plugin_id>/<version>/`。
- tool_id 跨版本稳定：`tp_<agent_id>_<plugin_id>`；升级只切模块指针，场景绑定不动。

## 2. manifest.yaml 全字段

```yaml
id: risk_gate            # 必填，[a-z0-9_]{1,24}，与包目录名一致
version: 1.0.0           # 必填，严格 semver x.y.z（无预发布/构建后缀）
name: 风控守门员          # 必填，展示名 ≤40 字符
description: 取租户风控数据前置判定   # 必填，≤200 字符
requires_core: "^1.0.0"  # 必填，仅支持 ^x.y.z；主版本相等且宿主版本 ≥ 要求版本
hook: gatekeeper         # 必填，gatekeeper | reply_finalizer（单包单 hook，跨版本不可变）
entry: hook.py:check     # 条件必填：<纯文件名.py>:<async 函数名>；纯 rules 包必须省略
                         # 检查脚本要求该函数是入口文件中的模块级 async def（左移，宿主到安装自检才查）
fail_mode: close         # 必填，open | close（风控类 close，普通校验 open）
timeout_ms: 3000         # 可选，默认 3000，范围 100..10000
config_schema:           # 可选，JSON Schema object；声明后可经后台 /tools/{tool_id}/config 配置
  type: object
  properties:
    api_token: {type: string, secret: true}   # 密钥字段必须布尔标志 secret: true（写 format: secret 无效）
```

跨版本一致性：同一 plugin_id 新版本 hook 必须与已装版本一致，否则宿主 409 拒装。
同版本重复上传 409。安装时宿主做离线自检（样例 ctx 干跑 entry，返回任意 Verdict 即通过）。

## 3. SDK 契约（插件唯一允许 import 的宿主模块）

```python
from app.tenant_plugins.sdk import Pass, Warn, Reject, PluginContext, PluginHttpError

# Verdict 三态（frozen dataclass）：
Pass()                  # 放行
Warn(code, message)     # 放行但记录
Reject(code, message)   # 业务拦截：① 短路收口；⑥ 替换最终回复（不重规划）

@dataclass
class PluginContext:
    tenant: str                  # = agent_id
    plugin_id: str
    scenario_id: str
    session_id: str
    user_id: str
    user_message: str
    history_messages: list       # [{"role","content"}]
    deadline: float              # time.monotonic() 绝对截止（宿主设定，插件只读）
    draft_reply: str = ""        # 仅 reply_finalizer：内置收口产出的草稿回复
    intents: list                # 仅 reply_finalizer
    tool_results: list           # 仅 reply_finalizer；8417db5 起含重规划后失败/不可用步骤，reason 为可读错误正文
    http: object                 # 宿主注入 HttpApi，插件不构造
    log: object                  # callable(level: str, msg: str)
    cache: dict                  # 单次调用内 scratch，跨调用不保证
    secrets: dict                # 宿主解密后的运行配置明文（config_schema 声明的字段）
```

入口契约：`async def <entry>(ctx: PluginContext) -> Verdict`。必须返回三态之一，返回其他类型按故障处理。

HttpApi（仅 GET、仅 http/https 绝对 URL）：

```python
data = await ctx.http.get_json(url, *, timeout=2.0, cache_ttl=0.0)  # -> dict | list
```

- 非 2xx 抛 `PluginHttpError`（含 `.status`）；不跟随重定向，3xx 同样按 PluginHttpError 抛出。
- 超时抛内置 `TimeoutError`（Python 3.11 起 `asyncio.TimeoutError` 是其别名；asyncio 不在
  import 白名单，插件应写 `except TimeoutError`，不要 import asyncio）。
- url 非法、响应不是合法 JSON、JSON 不是 object/array 均抛 `ValueError`。
- 网络传输错误（DNS 失败/连接重置等）重试 1 次后抛宿主 httpx 异常类型；httpx 不在白名单，
  插件无法按类型捕获，取数兜底请用 `except Exception`。
- 实际超时 = min(timeout, ctx.deadline - now)，预算耗尽直接 TimeoutError。
- 网络错误/5xx 自动重试 1 次；4xx 不重试；响应体上限 1MB。
- cache_ttl>0 按 (plugin_id, url) 内存缓存，命中返回深拷贝，进程重启失效。
- 每插件并发上限 4（宿主 Semaphore）。

## 4. 插件代码纪律（AST 强制 + 契约要求）

import 白名单：`app.tenant_plugins.sdk` + stdlib 纯计算模块
{json, re, math, datetime, typing, dataclasses, decimal, hashlib, hmac, base64,
collections, itertools, functools, string, textwrap, uuid, statistics}。
包内兄弟文件互 import 一律**相对导入**（`from . import helper`），禁止顶级裸名 import 兄弟文件。
其余绝对 import（os/sys/socket/subprocess/requests/httpx/pathlib/asyncio 等）一律拒绝。

禁止调用：eval/exec/compile/__import__/globals/locals/vars/getattr/setattr/delattr/open/input。
禁止形态：模块级可变容器赋值（list/dict/set 字面量或推导式）；模块级 asyncio.create_task/ensure_future/Thread/Timer。
警告级（不阻断）：`while True` 无显式 break。

契约前提（热更不卸载的基础）：插件纯函数 + ctx；禁模块级可变全局状态；禁自启后台任务；
禁任何直接网络/文件/环境 IO——取数一律 ctx.http。无 LLM 通道（SDK 不提供模型调用）。
**这不是沙箱**：AST 是防事故 lint，信任边界 = 仅后台管理员可上传。

## 5. rules.yaml（可选，配置化规则，毫秒级热改不重载模块）

```yaml
target: reply            # reply | user_message | tool_results
rules:
  - field: final_reply   # target=reply/user_message 时固定写 final_reply/user_message；tool_results 为逐条结果 dict 内键路径（a.b）
    op: required         # required | regex | range | enum | equals_field
    value: null          # required 无 value；regex 正则串；range [min,max]；enum 列表；equals_field 另一键路径
    code: MISSING_REPLY  # 必填，[A-Z0-9_]{1,32}
    message: 回复不能为空  # 必填，≤200 字符
    level: reject        # reject | warn，默认 reject
```

op 语义：required=非空；regex=re.search 命中则**通过**；range=闭区间内通过；enum=在列表内通过；
equals_field=两键路径取值相等通过（两侧都缺失 None==None 视为通过）。键路径缺失视为 None。
target=tool_results 逐条检查。执行顺序：先 rules，任一 reject 即短路（不进代码 hook）；
warn 只保留第一条；全过再跑代码 hook（无 hook 则 rules 结果即最终）。
代码 hook 返回 Pass 时保留 rules 的 warn；返回 Warn/Reject 时以 hook 结果为准（rules warn 被覆盖）。
rules 解析失败按插件故障走 fail_mode。
注意宿主校验时机：纯 rules 包在安装自检时解析 rules（失败拒装）；代码包的 rules 到运行期才解析
（坏了按故障分流）。本 skill 的检查脚本对两种包都在构建期提前校验 rules 内容，并要求 entry
指向模块级 async def——刻意左移，比宿主更严。

## 6. Verdict 语义（宿主适配层行为，开发者据此设计）

- ① gatekeeper：Pass/Warn → 放行进入管道；Reject → 短路，message 直接作为拦截回复。
- ⑥ reply_finalizer：宿主先跑内置收口产出草稿，再交插件校验。Pass/Warn → 原样交付；
  Reject → message 替换最终回复（SSE 丢弃草稿段、关闭预览、推单段拦截回复），不回炉不重规划。
- 故障（raise/超时/返回非 Verdict/rules 解析失败）：fail_mode=open → 按 Pass 放行 + 告警；
  close → Reject("PLUGIN_UNAVAILABLE", "服务暂时不可用，请稍后再试") + 告警。
- 熔断：连续 5 次故障打开 60s（按 agent+plugin 隔离），打开期按 fail_mode 降级，半开单探测自动恢复。

## 7. 上传与管理（后台「管道插件 → 扩展插件包」区）

上传（multipart：agent_id + file）→ 列表 → 版本切换 activate → 启停 toggle → 卸载（有场景绑定 409，先改绑）→ 导出 → 执行日志（最近 200 条）。
上传新版本立即激活并**强制启用**（即使插件此前处于停用状态）；activate/toggle 则保留启停状态。
API 前缀 /api/tenant-plugins，鉴权 mcp:manage + agent scope。停用后运行时槽位自动回退内置默认，不断会话。