"""发布客户端安装包（App APK / 工作站 dmg），可选同时发布代码热更 zip。

供构建脚本或 AI agent 调用：走与后台「终端管理」完全相同的三步链路
（换上传凭证 → 直传 OSS → 落库），只是鉴权改用发布令牌而非管理员登录。

用法::

    export OH_RELEASE_PUBLISH_TOKEN=...
    python -m app.scripts.publish_release \\
        --platform mac --arch arm64 \\
        --version-name 0.2.0 --notes "修复若干问题" \\
        --file release/Ocean-Harness-0.2.0-arm64.dmg \\
        --hot-dir out --hot-base-version 1.0.7

令牌只解锁上传凭证与落库两个接口；读取版本记录、下架仍需管理员登录。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import uuid
import zipfile
from pathlib import Path

import httpx

DEFAULT_BASE_URL = "https://example.com:8088"
PLATFORM_EXTENSIONS = {"android": "apk", "mac": "dmg", "win": "exe"}
HOT_PLATFORMS = ("mac", "win")
CHUNK = 8 * 1024 * 1024


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def semver_to_code(version_name: str) -> int:
    parts = version_name.strip().split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise SystemExit(f"版本号必须是 x.y.z 形式：{version_name}")
    major, minor, patch = (int(part) for part in parts)
    return major * 10000 + minor * 100 + patch


def zip_hot_dir(source: Path, output: Path) -> None:
    """Pack `out/` as `<out>/...` entries; the client extracts relative to its own dir."""
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_dir():
                continue
            rel = path.relative_to(source)
            if ".DS_Store" in rel.parts:
                continue
            archive.write(path, Path("out") / rel)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="发布客户端安装包")
    parser.add_argument("--file", required=True, help="安装包路径")
    parser.add_argument("--app", default="", help="终端应用 slug（不传走默认应用）")
    parser.add_argument("--platform", required=True, choices=sorted(PLATFORM_EXTENSIONS))
    parser.add_argument("--arch", default="any", help="arm64 / x64 / any")
    parser.add_argument("--version-name", required=True, help="展示版本号，如 1.3.3")
    parser.add_argument("--version-code", type=int, help="整数版本号；缺省按版本号换算")
    parser.add_argument("--notes", default="", help="更新内容")
    parser.add_argument("--base-url", default=os.environ.get("OH_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只上传到 OSS 并打印结果，不落库（供人工确认后再发布）",
    )
    parser.add_argument(
        "--hot-dir",
        default="",
        help="热更代码目录（通常为工作站 out/），会自动打成 zip 上传",
    )
    parser.add_argument("--hot-file", default="", help="现成的热更 zip 文件（与 --hot-dir 二选一）")
    parser.add_argument(
        "--hot-base-version",
        default="",
        help="热更包要求的最低基础安装包版本（x.y.z）；缺省取当前最新版本",
    )
    return parser.parse_args()


def post_to_oss(policy: dict, path: Path) -> None:
    boundary = uuid.uuid4().hex
    # PostObject 要求 policy 字段在前、file 在最后。
    fields = list(policy["fields"].items())
    body = b""
    for name, value in fields:
        body += (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        ).encode()
    body += (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        f"Content-Type: {policy['fields'].get('Content-Type', 'application/octet-stream')}\r\n\r\n"
    ).encode()

    with httpx.Client(timeout=None, verify=False) as uploader:
        with path.open("rb") as handle:

            def stream():
                yield body
                for block in iter(lambda: handle.read(CHUNK), b""):
                    yield block
                yield f"\r\n--{boundary}--\r\n".encode()

            upload = uploader.post(
                policy["host"],
                content=stream(),
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
    if upload.status_code not in (200, 204):
        raise SystemExit(f"上传 OSS 失败（HTTP {upload.status_code}）：{upload.text[:500]}")


def resolve_hot_path(args: argparse.Namespace) -> Path | None:
    if args.hot_dir and args.hot_file:
        raise SystemExit("--hot-dir 与 --hot-file 只能二选一")
    if args.hot_dir:
        source = Path(args.hot_dir).expanduser().resolve()
        if not source.is_dir():
            raise SystemExit(f"热更目录不存在：{source}")
        if not (source / "main" / "index.js").is_file() and not (source / "out" / "main" / "index.js").is_file():
            raise SystemExit("热更目录里找不到 main/index.js，请传工作站的 out/ 目录")
        if (source / "out").is_dir():
            source = source / "out"
        output = Path.cwd() / f".hot-{args.version_name}.zip"
        zip_hot_dir(source, output)
        return output
    if args.hot_file:
        path = Path(args.hot_file).expanduser().resolve()
        if not path.is_file():
            raise SystemExit(f"热更包不存在：{path}")
        if path.suffix.lower() != ".zip":
            raise SystemExit("热更包必须是 .zip 文件")
        return path
    return None


def main() -> int:
    args = parse_args()
    path = Path(args.file).expanduser().resolve()
    if not path.is_file():
        raise SystemExit(f"文件不存在：{path}")

    ext = path.suffix.lstrip(".").lower()
    expected = PLATFORM_EXTENSIONS[args.platform]
    if ext != expected:
        raise SystemExit(f"{args.platform} 平台只接受 .{expected} 安装包，当前是 .{ext}")

    token = os.environ.get("OH_RELEASE_PUBLISH_TOKEN", "").strip()
    if not token:
        raise SystemExit("缺少环境变量 OH_RELEASE_PUBLISH_TOKEN")

    version_code = args.version_code or semver_to_code(args.version_name)
    hot_path = resolve_hot_path(args)
    if hot_path is not None and args.platform not in HOT_PLATFORMS:
        raise SystemExit(f"仅 {'/'.join(HOT_PLATFORMS)} 平台支持热更包，当前是 {args.platform}")

    size = path.stat().st_size
    print(f"文件    : {path.name}（{size / 1024 / 1024:.1f} MB）")
    print(f"平台    : {args.platform} / {args.arch}")
    print(f"版本    : {args.version_name}（{version_code}）")

    print("计算校验值…")
    sha256 = sha256_of(path)

    base = args.base_url.rstrip("/")
    headers = {"X-Release-Token": token}
    payload = {
        "platform": args.platform,
        "arch": args.arch,
        "version_code": version_code,
        "version_name": args.version_name,
        "release_notes": args.notes,
        "file_name": path.name,
        "file_ext": ext,
        "size_bytes": size,
        "sha256": sha256,
    }
    if args.app.strip():
        payload["app_slug"] = args.app.strip()

    hot_size = 0
    hot_sha = ""
    hot_name = ""
    if hot_path is not None:
        hot_size = hot_path.stat().st_size
        print(f"热更包  : {hot_path.name}（{hot_size / 1024 / 1024:.2f} MB）")
        hot_sha = sha256_of(hot_path)
        hot_name = hot_path.name

    try:
        with httpx.Client(timeout=60.0, verify=False) as client:
            response = client.post(
                f"{base}/api/client-releases/upload-policy", json=payload, headers=headers
            )
            if response.status_code != 200:
                raise SystemExit(f"换取上传凭证失败（HTTP {response.status_code}）：{response.text}")
            policy = response.json()
            latest = policy.get("latest_version_code")
            if latest is not None:
                print(f"当前最新: {latest}")

            print(f"上传到 OSS：{policy['oss_key']}")
            post_to_oss(policy, path)

            if hot_path is not None:
                base_code = (
                    semver_to_code(args.hot_base_version)
                    if args.hot_base_version
                    else int(latest or 0)
                )
                if base_code <= 0:
                    raise SystemExit(
                        "尚无已发布的完整安装包作为基础版本，无法发布热更包；"
                        "请先发布一个包含热更引导的完整包，或用 --hot-base-version 指定"
                    )
                if base_code > version_code:
                    raise SystemExit("--hot-base-version 不能高于当前版本")
                payload["hot_file_name"] = hot_name
                payload["hot_size_bytes"] = hot_size
                payload["hot_sha256"] = hot_sha
                payload["hot_min_base_version_code"] = base_code
                hot_payload = dict(payload)
                hot_payload["file_name"] = hot_name
                hot_payload["file_ext"] = "zip"
                hot_payload["size_bytes"] = hot_size
                hot_payload["sha256"] = hot_sha
                hot_payload["file_kind"] = "hot"
                hot_policy_resp = client.post(
                    f"{base}/api/client-releases/upload-policy",
                    json=hot_payload,
                    headers=headers,
                )
                if hot_policy_resp.status_code != 200:
                    raise SystemExit(
                        f"换取热更上传凭证失败（HTTP {hot_policy_resp.status_code}）：{hot_policy_resp.text}"
                    )
                hot_policy = hot_policy_resp.json()
                print(f"上传热更包到 OSS：{hot_policy['oss_key']}")
                post_to_oss(hot_policy, hot_path)
                print(f"热更要求最低基础版本：{base_code}")

            if args.dry_run:
                print("\n--dry-run：已上传但未落库，客户端不会看到该版本。")
                print("确认无误后去掉 --dry-run 重新执行即可发布。")
                return 0

            created = client.post(
                f"{base}/api/client-releases/releases", json=payload, headers=headers
            )
            if created.status_code != 200:
                raise SystemExit(f"落库失败（HTTP {created.status_code}）：{created.text}")
            release = created.json()
    finally:
        if args.hot_dir and hot_path is not None:
            hot_path.unlink(missing_ok=True)

    print(f"\n发布成功：{release['version_name']}（{release['version_code']}）")
    print(f"下载地址：{base}{release['download_url']}")
    if hot_name:
        hot_url = f"/open/v1/download/{release['platform']}/{release['arch'] or 'any'}/hot/latest"
        print(f"热更地址：{base}{hot_url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
