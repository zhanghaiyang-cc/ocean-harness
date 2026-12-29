"""批量跑黄金集 query，产出 run.jsonl 供 rag-system-optimization skill 的 eval_retrieval.py 评测。"""
from __future__ import annotations

import argparse
import csv
import json

from kb_api import ApiError, add_common_args, chunk_id, client_from_args, write_jsonl_atomic

TOP_K_MAX = 20  # 服务端 SEARCH_TEST_TOP_K_MAX


def load_golden(path: str) -> list[dict]:
    rows: list[dict] = []
    if path.lower().endswith(".csv"):
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            for raw in csv.DictReader(fh):
                rows.append({
                    "qid": (raw.get("qid") or "").strip(),
                    "query": (raw.get("query") or "").strip(),
                    "relevant": [x.strip() for x in (raw.get("relevant_chunk_ids") or "").split("|") if x.strip()],
                    "type": (raw.get("type") or "unknown").strip(),
                })
    else:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
    bad = [r.get("qid") for r in rows if not r.get("qid") or not r.get("query")]
    if bad:
        raise SystemExit("黄金集缺 qid/query: %s" % bad[:5])
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(
        description="批量检索黄金集 query，输出 eval_retrieval.py 的 run JSONL",
        epilog=(
            "示例: python3 run_retrieval.py --kb 运营知识库 --golden golden.csv "
            "--out run.jsonl --golden-out golden.jsonl --username admin\n"
            "黄金集兼容 skill 的 assets/golden-set-template.csv（relevant_chunk_ids 用 | 分隔）或 JSONL。\n"
            "注意: search 端点与后台召回测试相同，KB 配置了总结模型时每条 query 会触发一次 LLM 总结，"
            "评测只取 items；请求会计入用量统计（knowledge_preview）。"
        ),
    )
    ap.add_argument("--kb", required=True, help="知识库 ID 或名称")
    ap.add_argument("--golden", required=True, help="黄金集 CSV 或 JSONL")
    ap.add_argument("--out", default="run.jsonl", help="检索结果输出，默认 %(default)s")
    ap.add_argument("--golden-out", default="", help="可选：把黄金集归一化为 JSONL（eval_retrieval.py 只吃 JSONL）")
    ap.add_argument("--top-k", type=int, default=20, help="召回条数，1-20，默认 20 覆盖 Recall@20")
    ap.add_argument("--semantic-ratio", type=float, default=None, help="临时覆盖混合检索语义权重，做单变量 A/B")
    add_common_args(ap)
    args = ap.parse_args()
    if not 1 <= args.top_k <= TOP_K_MAX:
        raise SystemExit("--top-k 须在 1-%d（服务端上限）" % TOP_K_MAX)

    golden = load_golden(args.golden)
    client = client_from_args(args)
    kb = client.resolve_kb(args.kb)

    run: list[dict] = []
    empty = 0
    for i, g in enumerate(golden, 1):
        result = client.search(kb["id"], g["query"], args.top_k, args.semantic_ratio)
        items = sorted(result["items"], key=lambda it: int(it.get("rank") or 0))
        retrieved = [
            chunk_id(str(it["file_id"]), int(it["chunk_index"]), str(it.get("modality") or "text"))
            for it in items
        ]
        if not retrieved:
            empty += 1
        run.append({"qid": g["qid"], "retrieved": retrieved})
        if i % 10 == 0 or i == len(golden):
            print("进度 %d/%d" % (i, len(golden)))

    write_jsonl_atomic(args.out, run)
    if args.golden_out:
        write_jsonl_atomic(args.golden_out, golden)
    print("共 %d 条 query，%d 条空召回 → %s" % (len(run), empty, args.out))
    if args.golden_out:
        print("黄金集 JSONL → %s" % args.golden_out)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ApiError as exc:
        raise SystemExit(str(exc))