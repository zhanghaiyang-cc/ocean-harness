---
name: extension-plugin-builder
description: Ocean Harness 扩展插件包（租户插件 zip）构建助手。能力：①需求澄清与模板脚手架（①守门员/⑥收口校验两槽位）②manifest/rules.yaml/PluginContext SDK 契约指导 ③静态检查硬门禁（zip 安全/manifest/AST 白名单/semver，与宿主 scanner 同规则）④一键打包与上传前复检。当用户要开发、构建、打包、校验 Ocean Harness 扩展插件包/租户插件 zip，或询问插件 manifest、rules.yaml、ctx.http、PluginContext、fail_mode、热更版本规则时使用。
---

# Ocean Harness 扩展插件包构建

辅助开发者按宿主契约构建可上传的扩展插件 zip：模板起步 → 契约指导 → 静态检查硬门禁 → 打包复检。
宿主机制：zip 经后台上传、按 agent 隔离、版本化加载免重启热更；**非沙箱**，信任边界=仅管理员可上传。

## 工作流程（按序执行，检查不过不得打包）

### 1. 澄清需求（最多问 2 个问题，其余按默认）
- 槽位：`gatekeeper`（① 前置判定，Reject 短路拦截）还是 `reply_finalizer`（⑥ 收口后校验草稿回复，Reject 替换回复、不重规划）？
- 故障策略 `fail_mode`：风控/合规类用 `close`（故障即拦截），普通校验用 `open`（故障放行+告警）。默认 open。
- 判定逻辑能否纯配置化？能 → 优先纯 rules 包（改规则毫秒级热生效，不重载代码）；需要取数/复杂逻辑 → 代码包（取数只能 `ctx.http.get_json`，仅 GET）。
- plugin_id（[a-z0-9_]{1,24}）、展示名、版本号（严格 x.y.z）。

### 2. 脚手架
复制对应模板到工作目录（目录名必须等于 manifest.id）：
- `assets/gatekeeper/` → 代码包骨架（manifest.yaml + hook.py）
- `assets/reply_finalizer/` → rules + 代码混合骨架（manifest.yaml + rules.yaml + hook.py）
改 id/name/description/version；替换示例 URL 与判定逻辑。

### 3. 编写插件（契约细节读 `references/contract.md`）
核心纪律，违反即检查失败或运行期故障：
- 入口 `async def <entry>(ctx) -> Pass|Warn|Reject`，必须返回三态之一。
- 唯一宿主 import：`from app.tenant_plugins.sdk import ...`；其余仅限纯计算 stdlib 白名单；兄弟文件用相对导入 `from . import helper`。
- 禁模块级可变容器（list/dict/set；不可变 tuple/常量允许）、禁自启后台任务、禁直接网络/文件/环境 IO、无 LLM 通道。
- 取数 `await ctx.http.get_json(url, timeout=…, cache_ttl=…)`；密钥走 manifest `config_schema` 的 `secret: true` 字段，运行时从 `ctx.secrets` 读（安装自检时 secrets 为空 dict，hook 必须容忍）。
- ⑥ 插件校验对象是 `ctx.draft_reply`（内置收口已生成草稿）；不要试图自己生成回复。
- 能配置化的判定写 rules.yaml（required/regex/range/enum/equals_field），先 rules 后代码 hook。

### 4. 静态检查（硬门禁，fail-closed）
```bash
python <skill_dir>/scripts/plugin_check.py check <pkg_dir>
```
- 退出码 0 才允许进入下一步；任何 `[ERROR]` 必须修复后重跑，不得绕过、不得改脚本放宽规则。
- `[WARN]`（如 while True 无 break）不阻断，但须向用户如实提示残余风险（同步死循环会卡死宿主事件循环，asyncio 超时挡不住）。
- 脚本依赖 PyYAML；缺失时按提示 `pip install pyyaml`。宿主 CORE_VERSION 升级后用 `--core-version` 指定新基准。

### 5. 打包与复检
```bash
python <skill_dir>/scripts/plugin_check.py pack <pkg_dir> -o dist/<id>-<version>.zip
python <skill_dir>/scripts/plugin_check.py check-zip dist/<id>-<version>.zip
```
pack 内置同一套检查，失败不出包。产物交付用户，附一句话说明：槽位、fail_mode、版本、需要的密钥配置（如有）。

### 6. 上传与版本迭代（告知用户操作路径）
- 后台「管道插件 → 扩展插件包」：选 Agent → 上传 zip → 场景装配页绑定 ①/⑥ 槽位。
- 升级：version 递增（同 hook），上传即热更，绑定不动；同版本重复上传 409；改 hook 409。
  注意：上传新版本会强制启用插件（即使此前已停用），停用回退状态会被升级覆盖。
- 卸载前必须先改绑（有绑定 409）；停用开关可即时回退内置默认。

## 边界
- 本 skill 只做构建侧；不修改宿主代码、不代用户上传（上传需管理员权限与目标 agent）。
- 检查脚本是宿主 `app/tenant_plugins/scanner.py` 的离线镜像（对齐 ocean_harness@40a5627，CORE_VERSION 1.0.0），并刻意更严：rules.yaml 内容在构建期即校验（宿主对代码包到运行期才解析）；entry 函数必须是入口文件中的模块级 async def（宿主到安装自检才查）。宿主契约变更时以宿主为准并同步本 skill。
- 不做沙箱执行、不运行包内代码；自检干跑由宿主安装时完成（离线 stub，不打真网络）。

## Resources
- `scripts/plugin_check.py` — check / pack / check-zip 三命令，stdlib+PyYAML，退出码 0/1/2。
- `references/contract.md` — manifest 全字段、SDK/HttpApi、rules 语义、AST 规则、Verdict 行为、版本规则。
- `assets/gatekeeper/`、`assets/reply_finalizer/` — 两套可直接通过检查的模板包。