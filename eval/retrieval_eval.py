"""Offline tool-selection accuracy: does search put the right tool at the top?

Metrics per query set: top-1 accuracy, recall@1/3/5/k, MRR, nDCG@k and search latency (p50/p95).
Usage:  mcp-gateway eval --dataset eval/datasets/queries.jsonl --min-recall-at-3 0.85
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import sys
import time
from pathlib import Path
from typing import Any


def load_jsonl(path: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def score(ranked: list[str], expected: list[str], k: int) -> dict[str, float]:
    exp = set(expected)
    rank = next((i + 1 for i, t in enumerate(ranked) if t in exp), None)
    dcg = sum(1 / math.log2(i + 2) for i, t in enumerate(ranked[:k]) if t in exp)
    idcg = sum(1 / math.log2(i + 2) for i in range(min(len(exp), k)))
    return {
        "top1": float(rank == 1),
        "recall@1": float(rank is not None and rank <= 1),
        "recall@3": float(rank is not None and rank <= 3),
        "recall@5": float(rank is not None and rank <= 5),
        f"recall@{k}": float(rank is not None and rank <= k),
        "mrr": 1 / rank if rank else 0.0,
        f"ndcg@{k}": dcg / idcg if idcg else 0.0,
    }


async def evaluate(dataset: str, k: int) -> dict[str, Any]:
    from mcp_gateway.container import get_container
    from mcp_gateway.registry.sync import sync_registry

    c = get_container()
    if not c.store.list_tools():
        await sync_registry(c.config, c.store, c.upstreams, c.index, c.counter)
    rows = load_jsonl(dataset)
    per: list[dict[str, Any]] = []
    lat: list[float] = []
    for row in rows:
        t0 = time.perf_counter()
        hits = c.index.search(row["query"], top_k=k, allowed=None)
        lat.append((time.perf_counter() - t0) * 1000)
        ranked = [h.tool_id for h in hits]
        s = score(ranked, row["expected"], k)
        per.append({"query": row["query"], "expected": row["expected"], "got": ranked[:3], **s})
    keys = [key for key in per[0] if key not in ("query", "expected", "got")] if per else []
    summary = {key: round(statistics.fmean(p[key] for p in per), 4) for key in keys}
    lat_sorted = sorted(lat)
    return {
        "dataset": dataset,
        "queries": len(per),
        "tools_indexed": c.index.current().size,
        "embedder": c.index.current().embedder_id,
        "metrics": summary,
        "latency_ms": {"p50": round(statistics.median(lat), 2),
                       "p95": round(lat_sorted[max(0, int(len(lat) * 0.95) - 1)], 2)} if lat else {},
        "misses": [p for p in per if p["top1"] < 1],
    }


def main(args: argparse.Namespace) -> None:
    report = asyncio.run(evaluate(args.dataset, args.k))
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(report, indent=2))
    m = report["metrics"]
    print(f"{report['queries']} queries over {report['tools_indexed']} tools ({report['embedder']})")
    for key, v in m.items():
        print(f"  {key:<10} {v:.3f}")
    print(f"  latency    p50={report['latency_ms']['p50']}ms p95={report['latency_ms']['p95']}ms")
    for miss in report["misses"][:10]:
        print(f"  miss: {miss['query']!r} expected {miss['expected'][0]} got {miss['got']}")
    print(f"report: {args.out}")
    if m.get("recall@3", 0) < args.min_recall_at_3:
        print(f"FAIL: recall@3 {m['recall@3']:.3f} < {args.min_recall_at_3}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    from mcp_gateway.cli import build_parser

    main(build_parser().parse_args(["eval", *sys.argv[1:]]))
