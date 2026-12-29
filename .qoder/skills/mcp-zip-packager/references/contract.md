# MCP 工具包契约（zipkit）

工具包 = 一个 zip，含 `manifest.yaml` + 工具代码（可含 `requirements.txt`）。
后台上传后由独立的 zipkit 服务为每个包拉起**独立进程 + 独立 venv**，
harness 通过既有外部 MCP 链路接入全局工具池。**非沙箱**（信任边界=上传管理员），
只做进程隔离与资源限额。

## 目录结构（zip 内相对路径）

```
manifest.yaml          # 必须位于根，不可改名
requirements.txt       # 可选；无第三方依赖时写注释或留空
tools/                 # 工具代码（允许子目录、任意深度）
  __init__.py
  xxx.py
```

- 允许子目录；`manifest.yaml` 必须在根。
- **右键压缩文件夹**（macOS Finder / Windows 资源管理器）产物会被自动兼容：若所有文件都在同一个顶层目录下、根上无 `manifest.yaml`，宿主自动剥掉那一层目录；`__MACOSX/`、`.DS_Store`、`Thumbs.db`、`desktop.ini`、`._*` 等系统垃圾文件静默忽略。仍推荐用打包脚本产出最干净的结构。
- 禁止：符号链接、绝对路径、`..` 穿越、反斜杠路径。
- 禁入目录/文件（任一路径段命中即拒）：`.staging-*`、`venv`、`__pycache__`、`.git`、`node_modules`、`package.json`、`state.json`。
- 限额（默认）：整包 ≤10MB、单文件 ≤2MB、文件数 ≤50。`runner.py`/`venv/`/`package.json`/`state.json` 由宿主生成，勿打进包。

## manifest.yaml 全字段

```yaml
id: weather_tools          # 必填 [a-z0-9_]{1,24}，须与顶层目录名一致
slug: wthr                 # 必填 [a-z0-9]{4,8}，全局唯一，安装后永不改
version: 1.0.0             # 必填 严格 semver x.y.z
name: 天气工具              # 必填 ≤40
description: 查询天气        # 必填 ≤200
requires_host: "^1.0.0"    # 必填，与宿主 CORE_VERSION 比对（^主版本 且 >=）
timeout_ms: 15000          # 可选，默认 15000，范围 1000..60000（单次工具调用超时）
auto_enable: true          # 可选，默认 true；首次出现的工具是否自动启用
config_schema:             # 可选；声明后后台出现「配置」表单，config_key 固定 zipkit_<id>
  type: object
  required: [api_key]
  properties:
    api_key: {type: string, secret: true, title: API Key}
tools:                     # 必填 ≥1
  - name: get_weather      # 必填 [A-Za-z0-9_]{1,60}，包内唯一（远端工具名）
    title: 查天气            # 可选，默认 name
    description: 按城市查天气 # 必填 ≤500
    entry: tools.weather:get_weather   # 必填 <模块路径>:<函数名>，相对包根
    input_schema:          # 必填 type=object 的 JSON Schema
      type: object
      required: [city]
      properties: {city: {type: string}}
    read_only: true        # 可选，默认 false → readOnlyHint
    parallel_safe: false   # 可选，默认 false；仅 read_only 时有意义
    result_mode: reference # 可选，默认 reference；枚举 reference|passthrough
```

规则要点：
- `id` 改名=新包；`slug` 改名会被拒（409）；同一 `id` 换 `slug` 也会被拒。
- 工具增删跨版本允许：新增工具默认 `enabled=false`（除非 `auto_enable`）；删除的工具行转 `stale`、绑定保留但运行期不可用。
- 不要写 `crossScenario`（会被拒）：工具包不透传该注解。
- `entry` 函数必须是 `async def`，且签名是 `(args, secrets)` 两参（见下）。

## requirements.txt 约束

- 每行：`package[extras]op version`，`op ∈ {== >= <= ~= != > <}`；允许 `#` 注释与空行。
- 拒绝：行首 `-`（`-e`/`-r`/`--index-url`…）、`git+`、`http://`、`https://`、`file:`、`@`（PEP 508 URL）、绝对/相对路径。
- `fastmcp==4.1.8`、`pyyaml>=6.0.3`、`httpx>=0.27` 由宿主强制注入到每个包的 venv，**无需声明**；
  `fastmcp`/`pyyaml` 禁止在 requirements 覆盖（`httpx` 如需更高版本可显式写，通常不必）。
- 安装镜像由 `OH_ZIPKIT_PIP_INDEX_URL` 指定。

## 运行契约（工具函数）

```python
async def run(args: dict, secrets: dict) -> dict:
    # args：模型传入参数（按 input_schema 清洗后）
    # secrets：后台「配置」填写的明文；无 config_schema 时为 {}
    return {
        "content": [{"type": "text", "text": "给模型/用户看的文本"}],
        "structuredContent": {"usable": True, ...},   # 可选结构化字段
        "isError": False,                              # 失败置 True
    }
```

- 统一双参调用；不存在单参变体。
- 工具内异常：自行捕获返回 `isError=True` 信封；未捕获的异常 runner 会兜底转错误信封（不会断开连接）。
- 超时：runner 用 `timeout_ms` 兜底，超时返回错误信封（含 timeout 字样）。
- 密钥只从 `secrets` 读，**绝不写进 zip**；缺配置时返回明确的 `isError` 文案（提示后台去填）。
- 代码里可直接 `import httpx`（宿主注入，随 fastmcp 时代已过去，现在是独立运行时依赖）；其余第三方走 requirements，遵守白名单。
- 包内多模块可用相对导入（`from . import helper`）或 `from tools import xxx`（cwd=版本目录）。

## 上传后发生什么

1. zip 安全校验 → manifest 校验 → slug 唯一性回调 harness。
2. 解压落盘 → 建 venv 装依赖 → 起子进程 → 协议探测（initialize+tools/list）→ 自检。
3. harness 按 slug 登记 `oh_mcp_server` 行（`tool_id = ext_<slug>_<name>`），探测落库、刷新工具池、按 `auto_enable` 启用新工具。
4. 升级/回滚/停用/卸载重装均免重启主服务，`tool_id` 与绑定不变。

## 常见坑

- `slug` 大小写或含大写 → 拒绝；必须是 4-8 位小写字母数字。
- `id` 与目录名不一致 → 拒绝。
- 把 `venv/`、`__pycache__`、`.git` 打进包 → 拒绝。打包脚本会自动排除 `__pycache__/*.pyc`。
- `entry` 写成同步函数或单参 → 校验失败（检查脚本会报）。
- 把 API Key/令牌写进 manifest 或代码 → 安全隐患；改走 `config_schema` 的 `secret: true` 字段。
- 工具读取 secrets 前不判空 → 未配置时抛异常；应返回 `isError` 提示去后台配置。
- 启动报 `ModuleNotFoundError: No module named 'xxx'` → 该包漏在 `requirements.txt` 声明依赖；
  补上后升 `version` 重传。注意 `httpx` 虽由宿主注入，但**历史上**它曾随 fastmcp 传递，
  自研包若 `import httpx` 而宿主旧版未注入会失败——确认上传环境宿主 ≥ 补 httpx 的版本，或自行在 requirements 写 `httpx`。
- 上传报 `工具包进程提前退出：<异常>` → 括号内即 runner 真实 stderr 末行，按该异常定位；
  若只有 `All connection attempts failed`，说明是旧版宿主（错误未透传），升级 zipkit 服务后可见真实原因。