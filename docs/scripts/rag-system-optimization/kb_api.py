"""ocean_harness 知识库 HTTP API 客户端（仅标准库，Python 3.9+）。"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "http://127.0.0.1:8000"


class ApiError(RuntimeError):
    pass


class KbClient:
    def __init__(self, base_url: str, token: str = "", username: str = "", password: str = ""):
        self.root = base_url.rstrip("/") + "/api"
        self.token = token or os.environ.get("OH_EVAL_TOKEN", "")
        if not self.token and username:
            self.token = self._login(username, password or getpass.getpass())
        if not self.token:
            raise SystemExit("缺凭证：--token / 环境变量 OH_EVAL_TOKEN / --username [--password] 三选一")

    def _request(self, method: str, path: str, payload=None, timeout: int = 60, auth: bool = True):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = "Bearer " + self.token
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(self.root + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            raise ApiError("%s %s -> %s: %s" % (method, path, exc.code, body)) from exc
        except urllib.error.URLError as exc:
            raise ApiError("%s %s 连接失败: %s" % (method, path, exc.reason)) from exc

    def _login(self, username: str, password: str) -> str:
        data = self._request(
            "POST", "/auth/login", {"username": username, "password": password}, auth=False
        )
        return str(data["access_token"])

    def get(self, path: str):
        return self._request("GET", path)

    def resolve_kb(self, kb: str) -> dict:
        items = self.get("/knowledge/bases")["items"]
        for item in items:
            if item["id"] == kb:
                return item
        matches = [item for item in items if item["name"] == kb]
        if len(matches) == 1:
            return matches[0]
        names = ", ".join("%s(%s)" % (i["name"], i["id"]) for i in items)
        raise SystemExit("知识库 %r 不存在或重名，可选: %s" % (kb, names))

    def list_files(self, kb_id: str) -> list:
        return self.get("/knowledge/bases/%s/files" % kb_id)["items"]

    def iter_chunks(self, kb_id: str, file_id: str):
        offset = 0
        while True:
            data = self.get(
                "/knowledge/bases/%s/files/%s/chunks?offset=%d&limit=100" % (kb_id, file_id, offset)
            )
            for item in data["items"]:
                yield item
            offset += len(data["items"])
            if not data["items"] or offset >= int(data["total"]):
                break

    def search(self, kb_id: str, query: str, top_k: int, semantic_ratio=None) -> dict:
        payload = {"query": query, "top_k": top_k}
        if semantic_ratio is not None:
            payload["semantic_ratio"] = semantic_ratio
        return self._request(
            "POST", "/knowledge/bases/%s/search" % kb_id, payload, timeout=120
        )


def chunk_id(file_id: str, chunk_index: int, modality: str) -> str:
    if modality == "image":
        return "%s_img_%d" % (file_id, chunk_index)
    return "%s_%d" % (file_id, chunk_index)


def add_common_args(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL, help="服务地址，默认 %(default)s")
    ap.add_argument("--token", default="", help="Bearer JWT；也可用环境变量 OH_EVAL_TOKEN")
    ap.add_argument("--username", default="", help="无 token 时走 /api/auth/login")
    ap.add_argument("--password", default="", help="缺省时交互输入，避免留在 shell 历史")


def client_from_args(args) -> KbClient:
    return KbClient(args.base_url, token=args.token, username=args.username, password=args.password)


def write_jsonl_atomic(path: str, rows: list) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)