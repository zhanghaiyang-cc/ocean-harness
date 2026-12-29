---
name: mcp-zip-packager
description: 把一组 Python 工具打成可直接在 Ocean Harness 后台上传导入的 MCP 工具包 .zip（zipkit）。当用户要把某个内置/自研 MCP 工具或一组工具封装成可导入 zip、新建或修改工具包 manifest、校验/打包工具包 zip、排查工具包上传失败或 slug/entry/依赖报错时使用。覆盖 manifest.yaml 全字段、run(args,secrets) 运行契约、requirements 白名单、zip 安全校验，并提供与宿主同规则的检查/打包脚本。
---

# Ocean Harness MCP 工具包打包

把工具代码+manifest 打成一个 zip，上传后台「MCP 工具 → 工具包」即可导入；
宿主为每包拉起独立进程与独立 venv，经既有外部 MCP 链路接入工具池。
**非沙箱**：信任边界=上传管理员，只做进程隔离与资源限额。

## 工作流程（按序执行，检查不过不得交付）

### 1. 澄清（最多问 2 个问题，其余按默认）
- 工具清单：每个工具的远端名（`name`，[A-Za-z0-9_]{1,60}）、用途、入参 schema、是否只读。
- 是否需要后台配置密钥（API Key/令牌）：需要 → 设计 `config_schema`，密钥字段置 `secret: true`，运行时从 `secrets` 读；**绝不写进 zip**。
- 包身份：`id`（[a-z0-9_]{1,24}）、`slug`（[a-z0-9]{4,8}，全局唯一、永不改）、版本号（严格 x.y.z）。
- 是否需第三方依赖：需要 → 列入 `requirements.txt`（仅 PyPI 名称+版本约束，禁 URL/VCS/路径）。
  `fastmcp`、`pyyaml`、`httpx` 由宿主注入运行时，**无需声明**（`fastmcp`/`pyyaml` 禁止覆盖）。

### 2. 脚手架
在临时目录建包（目录名 = manifest.id）：
- 复制示例 `assets/example/` 作为骨架：`manifest.yaml` + `requirements.txt` + `tools/echo.py`。
- 按工具清单改写 `manifest.yaml` 的 `tools[]` 与 `config_schema`；替换 `tools/` 下的示例代码。
- 每个工具函数签名固定 `async def run(args: dict, secrets: dict) -> dict`，返回信封
  `{"content":[{"type":"text","text":...}], "structuredContent":{...}, "isError":bool}`。
- 详细字段/规则/坑见 `references/contract.md`（写 manifest 与代码前先读）。

### 3. 静态检查（硬门禁，fail-closed）
在 **ocean_harness 仓库根**执行（脚本复用宿主 `zipkit` 校验器，规则零漂移）：
```bash
uv run python <skill_dir>/scripts/zipkit_pack.py check <pkg_dir>
```
- 退出码 0 才允许打包；任何 `[ERROR]` 必须修复后重跑，不得改脚本放宽规则。
- 退出码 2 = 未在仓库根执行或缺 uv/zipkit，换正确目录重跑。

### 4. 打包
```bash
uv run python <skill_dir>/scripts/zipkit_pack.py pack <pkg_dir> <out.zip>
```
- `pack` 内部先跑 `check`，通过才产出 zip；`__pycache__/*.pyc` 自动排除。
- 输出的 zip 可直接在后台「MCP 工具 → 工具包」上传导入。
- 若用户直接「右键压缩文件夹」得到 zip（多一层目录壳、夹带 `__MACOSX`/`.DS_Store`），
  宿主会自动剥掉单一外层目录并忽略系统垃圾文件，无需手动清理；**但推荐仍用本脚本打包**，
  结构最干净、可复现。

### 5. 交付说明（给用户）
- 包身份：id / slug / version、工具数、是否带密钥、依赖清单。
- 导入后：工具以 `ext_<slug>_<工具名>` 出现在候选池；如声明了 `config_schema`，先到「工具包 → 配置」填密钥，否则该工具会因未配置暂不入候选。
- 升级/回滚/卸载不重启主服务、`tool_id` 与绑定不变；改 `slug` 或 `id` 等于新包。

## 修改已有包
用 `unpack` 解压后改：`uv run python <skill_dir>/scripts/zipkit_pack.py unpack <zip> <dir>`，
改完 `version` 递增，再 `check`/`pack`。

## 排查上传/启动失败
后台任务结果里的 `error` 字段会带**真实异常**（含 traceback 末行，如 `ModuleNotFoundError: ...`），
不再只是一句 `All connection attempts failed`。对照 `references/contract.md`「常见坑」定位：
- 缺依赖 → 在 `requirements.txt` 补该第三方包（`fastmcp`/`pyyaml`/`httpx` 例外，宿主已注入）。
- `entry` 非 async / 函数不存在 / 模块路径不对 → 检查脚本会报。
- 配置缺失 → 返回 `isError` 提示到后台「工具包 → 配置」填写。

## 资源
- `references/contract.md`：manifest 全字段、requirements 白名单、运行契约、上传后行为、常见坑。
- `scripts/zipkit_pack.py`：`check` / `pack` / `unpack`，与宿主校验同规则。
- `assets/example/`：最小可运行示例包，直接拷贝起步。