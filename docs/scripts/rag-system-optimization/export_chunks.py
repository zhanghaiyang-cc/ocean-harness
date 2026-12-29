"""导出知识库全部 chunk 为 chunks.jsonl，供 rag-system-optimization skill 的 chunk_probe.py 体检。"""
from __future__ import annotations

import argparse
import re
from collections import Counter

from kb_api import ApiError, add_common_args, chunk_id, client_from_args, write_jsonl_atomic

SECTION_RE = re.compile(r"^\[章节: (.+)\]$")
PAGE_RE = re.compile(r"^\[第(\d+)页\]$")
SHEET_RE = re.compile(r"^\[sheet: .+\]$")


def parse_prefix(content: str):
    heading_path: list[str] = []
    page = None
    for line in content.splitlines():
        line = line.strip()
        m = SECTION_RE.match(line)
        if m:
            heading_path = [part.strip() for part in m.group(1).split(" > ")]
            continue
        m = PAGE_RE.match(line)
        if m:
            page = int(m.group(1))
            continue
        if SHEET_RE.match(line):
            continue
        break
    return heading_path, page


def chunk_type(content: str, modality: str) -> str:
    if modality == "image":
        return "image"
    if "```" in content:
        return "code"
    lines = [ln for ln in content.splitlines() if ln.strip()]
    if sum(1 for ln in lines if "\t" in ln or ln.count("|") >= 2) >= 2:
        return "table"
    return "paragraph"


def main() -> int:
    ap = argparse.ArgumentParser(
        description="导出 KB chunks 为 chunk_probe.py 的输入 JSONL",
        epilog="示例: python3 export_chunks.py --kb 运营知识库 --out chunks.jsonl --username admin",
    )
    ap.add_argument("--kb", required=True, help="知识库 ID 或名称")
    ap.add_argument("--out", default="chunks.jsonl", help="输出路径，默认 %(default)s")
    add_common_args(ap)
    args = ap.parse_args()

    client = client_from_args(args)
    kb = client.resolve_kb(args.kb)
    rows: list[dict] = []
    files = client.list_files(kb["id"])
    for f in files:
        n = 0
        for item in client.iter_chunks(kb["id"], f["id"]):
            content = str(item["content"])
            modality = str(item.get("modality") or "text")
            heading_path, page = parse_prefix(content)
            row = {
                "id": chunk_id(f["id"], int(item["chunk_index"]), modality),
                "text": content,
                "doc_id": f["id"],
                "file_name": f["file_name"],
                "modality": modality,
                "type": chunk_type(content, modality),
                "heading_path": heading_path,
            }
            if page is not None:
                row["page"] = page
            rows.append(row)
            n += 1
        print("文件 %s: %d 块" % (f["file_name"], n))

    write_jsonl_atomic(args.out, rows)
    types = Counter(r["type"] for r in rows)
    print("共 %d 块（%s）→ %s" % (
        len(rows), ", ".join("%s %d" % kv for kv in sorted(types.items())), args.out))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ApiError as exc:
        raise SystemExit(str(exc))