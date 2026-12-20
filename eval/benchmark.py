"""Direct tool exposure vs dynamic discovery: tokens, cost, calls and task success.

Two modes:

* simulate (free, deterministic): replays each task's steps through the real gateway (real search, real upstream
  calls, real trimming) and computes what an agent loop would send to the model under four strategies:
  direct, direct + prompt caching, dynamic (gateway), dynamic + prompt caching. Token counts come from the
  configured counter (heuristic by default, or the Anthropic count_tokens endpoint with MGW_TOKEN_COUNTER=anthropic).

* llm (costs money): runs Claude in a manual tool-use loop for each task in three modes - direct (every upstream
  tool exposed), direct_cached (same with prompt caching) and dynamic (only tool_gateway) - and reports the exact
  usage the API billed, turns, tool calls, success (did the agent run the expected tools) and cost.

Usage:
    mcp-gateway bench                       # simulate, writes eval/reports/benchmark.{json,html}
    mcp-gateway bench --mode llm --limit 2  # real Claude runs (ant auth login, or set ANTHROPIC_API_KEY)
    mcp-gateway bench --mode llm --provider bedrock
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from mcp_gateway.metrics.tokens import llm_tool_name
from mcp_gateway.models import Principal
from mcp_gateway.server import TOOL_DESCRIPTION, TOOL_NAME, TOOL_SCHEMA

SYSTEM_PROMPT = (
    "You are an operations assistant for an engineering organization. Use the available tools to complete the "
    "user's task. Tool results come from test systems. Do not ask the user questions; make reasonable assumptions. "
    "Finish with a short summary of what you did."
)
TOOL_USE_SYSTEM_OVERHEAD = 350  # tokens the API adds when tools are present (estimate; same for every strategy)
FINAL_ANSWER_TOKENS = 120  # simulated length of the agent's closing summary
CALL_OVERHEAD_TOKENS = 25  # tool_use block framing around the JSON arguments
CACHE_WRITE = 1.25  # 5-minute cache write multiplier
CACHE_READ = 0.1
MAX_TURNS = 14


def load_tasks(path: str, limit: int) -> list[dict[str, Any]]:
    rows = [json.loads(x) for x in Path(path).read_text().splitlines() if x.strip()]
    return rows[:limit] if limit else rows


def _admin() -> Principal:
    return Principal(subject="benchmark", tenant="benchmark", roles=["admin"], auth_method="bench")


# ----------------------------------------------------------------------------------------------- simulation


@dataclass
class Turn:
    new_input: int  # tokens appended since the previous turn (or the whole prompt on turn 1)
    output: int


@dataclass
class StrategyResult:
    strategy: str
    turns: int = 0
    tool_calls: int = 0
    input_tokens: int = 0  # uncached input-token equivalent summed over turns
    output_tokens: int = 0
    cost_usd: float = 0.0
    selection_ok: bool = True
    notes: list[str] = field(default_factory=list)


def _replay(turns: list[Turn], strategy: str, cached: bool, price_in: float, price_out: float,
            calls: int) -> StrategyResult:
    """Each turn re-sends the whole conversation. With caching, the prefix sent last turn is a cache read and
    only the new tail is written to cache."""
    r = StrategyResult(strategy=strategy, turns=len(turns), tool_calls=calls)
    prefix = 0
    billed_in = 0.0
    for t in turns:
        total = prefix + t.new_input
        r.input_tokens += total
        billed_in += (prefix * CACHE_READ + t.new_input * CACHE_WRITE) if cached else total
        r.output_tokens += t.output
        prefix = total + t.output  # the assistant turn becomes part of the next prompt
    r.cost_usd = round(billed_in / 1e6 * price_in + r.output_tokens / 1e6 * price_out, 6)
    return r


async def simulate_task(c: Any, task: dict[str, Any], price_in: float, price_out: float) -> dict[str, Any]:
    gw = c.gateway
    p = _admin()
    count = c.counter.count_text
    visible, baseline_defs = gw.visible(p)
    gateway_def = gw.gateway_def_tokens
    head = count(SYSTEM_PROMPT) + count(task["prompt"]) + TOOL_USE_SYSTEM_OVERHEAD

    direct_turns: list[Turn] = [Turn(head + baseline_defs, 0)]
    dyn_turns: list[Turn] = [Turn(head + gateway_def, 0)]
    dyn_calls = 0
    selection_ok = True
    ranks: list[int | None] = []
    notes: list[str] = []

    for step in task["steps"]:
        tool, args = step["tool"], step["arguments"]
        exec_call = count(json.dumps({"tool": tool, "arguments": args})) + CALL_OVERHEAD_TOKENS
        # Direct: the model calls the tool directly and gets the full (untrimmed) result.
        full, _ = await gw.handle(p, {"action": "execute", "tool": tool, "arguments": args, "max_tokens": 1_000_000})
        full_tokens = count(json.dumps(full, separators=(",", ":")))
        direct_turns[-1].output += exec_call
        direct_turns.append(Turn(full_tokens, 0))

        # Dynamic: search (with the top schema inline), maybe describe, then execute with a trimmed result.
        search_req = {"action": "search", "query": step["query"], "include_schema": True}
        found, _ = await gw.handle(p, search_req)
        ids = [r["tool"] for r in found.get("results", [])]
        rank = ids.index(tool) + 1 if tool in ids else None
        ranks.append(rank)
        dyn_turns[-1].output += count(json.dumps(search_req)) + CALL_OVERHEAD_TOKENS
        dyn_turns.append(Turn(count(json.dumps(found, separators=(",", ":"))), 0))
        dyn_calls += 1
        if rank is None:
            selection_ok = False
            notes.append(f"search missed {tool} for {step['query']!r}; counted one extra describe call")
        if rank != 1:
            desc_req = {"action": "describe", "tools": [tool]}
            described, _ = await gw.handle(p, desc_req)
            dyn_turns[-1].output += count(json.dumps(desc_req)) + CALL_OVERHEAD_TOKENS
            dyn_turns.append(Turn(count(json.dumps(described, separators=(",", ":"))), 0))
            dyn_calls += 1
        trimmed, _ = await gw.handle(p, {"action": "execute", "tool": tool, "arguments": args})
        dyn_turns[-1].output += exec_call + 10
        dyn_turns.append(Turn(count(json.dumps(trimmed, separators=(",", ":"))), 0))
        dyn_calls += 1

    direct_turns[-1].output += FINAL_ANSWER_TOKENS
    dyn_turns[-1].output += FINAL_ANSWER_TOKENS
    n = len(task["steps"])
    results = [
        _replay(direct_turns, "direct", False, price_in, price_out, n),
        _replay(direct_turns, "direct_cached", True, price_in, price_out, n),
        _replay(dyn_turns, "dynamic", False, price_in, price_out, dyn_calls),
        _replay(dyn_turns, "dynamic_cached", True, price_in, price_out, dyn_calls),
    ]
    for r in results[2:]:
        r.selection_ok, r.notes = selection_ok, notes
    return {"task": task["id"], "prompt": task["prompt"], "steps": n, "tools_visible": len(visible),
            "search_ranks": ranks, "results": [asdict(r) for r in results]}


def catalog_projection(avg_tool_tokens: float, gateway_def: int, price_in: float) -> list[dict[str, Any]]:
    """Per-request tool-definition overhead as the catalog grows (the part dynamic discovery removes)."""
    rows = []
    for n in (10, 50, 100, 250, 500, 1000):
        direct = int(n * avg_tool_tokens)
        rows.append({"tools": n, "direct_definition_tokens": direct, "gateway_definition_tokens": gateway_def,
                     "saved_per_request": direct - gateway_def,
                     "saved_usd_per_1k_requests": round((direct - gateway_def) * 1000 / 1e6 * price_in, 4)})
    return rows


# --------------------------------------------------------------------------------------------- real LLM runs


def _client(provider: str, region: str) -> Any:
    if provider == "bedrock":
        from anthropic import AnthropicBedrockMantle

        return AnthropicBedrockMantle(aws_region=region)
    from anthropic import Anthropic

    return Anthropic()


def _llm_tools(c: Any, mode: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if mode == "dynamic":
        return [{"name": TOOL_NAME, "description": TOOL_DESCRIPTION, "input_schema": TOOL_SCHEMA}], {}
    names: dict[str, str] = {}
    tools = []
    for rec in sorted(c.gateway.tools().values(), key=lambda r: r.id):
        if rec.quarantined or rec.disabled:
            continue
        name = llm_tool_name(rec.id)
        names[name] = rec.id
        tools.append({"name": name, "description": rec.description or rec.name, "input_schema": rec.input_schema})
    return tools, names


async def run_llm_task(c: Any, client: Any, args: argparse.Namespace, task: dict[str, Any], mode: str,
                       price_in: float, price_out: float) -> dict[str, Any]:
    tools, names = _llm_tools(c, mode)
    p = _admin()
    messages: list[dict[str, Any]] = [{"role": "user", "content": task["prompt"]}]
    usage = {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}
    executed: list[str] = []
    calls = 0
    stop = ""
    turns = 0
    t0 = time.perf_counter()
    model = args.model
    if args.provider == "bedrock" and not model.startswith("anthropic."):
        model = f"anthropic.{model}"  # Bedrock model ids carry the provider prefix
    for turns in range(1, MAX_TURNS + 1):  # noqa: B007
        kw: dict[str, Any] = {"model": model, "max_tokens": 4096, "system": SYSTEM_PROMPT, "tools": tools,
                              "messages": messages, "output_config": {"effort": args.effort}}
        if mode == "direct_cached":
            kw["cache_control"] = {"type": "ephemeral"}
        if args.provider == "anthropic":
            # Server-side fallback if the model declines; first-party API only.
            kw.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            resp = await asyncio.to_thread(client.beta.messages.create, **kw)
        else:
            resp = await asyncio.to_thread(client.messages.create, **kw)
        for key in usage:
            usage[key] += int(getattr(resp.usage, key, 0) or 0)
        stop = resp.stop_reason or ""
        if stop == "refusal":
            break
        messages.append({"role": "assistant", "content": resp.content})  # thinking blocks included, unchanged
        if stop != "tool_use":
            break
        results = []
        for block in resp.content:
            if block.type != "tool_use":
                continue
            calls += 1
            if mode == "dynamic":
                req = dict(block.input)
            else:
                req = {"action": "execute", "tool": names.get(block.name, block.name), "arguments": block.input,
                       "max_tokens": 1_000_000}
            if req.get("action") == "execute":
                executed.append(str(req.get("tool")))
            payload, is_error = await c.gateway.handle(p, req)
            results.append({"type": "tool_result", "tool_use_id": block.id, "is_error": is_error,
                            "content": json.dumps(payload, separators=(",", ":"))})
        messages.append({"role": "user", "content": results})
    expected = {s["tool"] for s in task["steps"]}
    cost = ((usage["input_tokens"] + usage["cache_creation_input_tokens"] * CACHE_WRITE
             + usage["cache_read_input_tokens"] * CACHE_READ) / 1e6 * price_in
            + usage["output_tokens"] / 1e6 * price_out)
    return {"task": task["id"], "mode": mode, "turns": turns, "tool_calls": calls, "stop_reason": stop,
            "success": expected.issubset(executed), "executed": executed, "usage": usage,
            "total_input_tokens": usage["input_tokens"] + usage["cache_creation_input_tokens"]
            + usage["cache_read_input_tokens"],
            "cost_usd": round(cost, 6), "latency_s": round(time.perf_counter() - t0, 2)}


# ---------------------------------------------------------------------------------------------------- report


def _summarize(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for r in rows:
        s = out.setdefault(r[key], {"tasks": 0, "input_tokens": 0, "output_tokens": 0, "tool_calls": 0,
                                    "turns": 0, "cost_usd": 0.0, "success": 0})
        s["tasks"] += 1
        s["input_tokens"] += r.get("input_tokens", r.get("total_input_tokens", 0))
        s["output_tokens"] += r.get("output_tokens", r.get("usage", {}).get("output_tokens", 0))
        s["tool_calls"] += r["tool_calls"]
        s["turns"] += r["turns"]
        s["cost_usd"] = round(s["cost_usd"] + r["cost_usd"], 6)
        s["success"] += int(r.get("success", r.get("selection_ok", True)))
    base = out.get("direct")
    for s in out.values():
        s["success_rate"] = round(s["success"] / max(1, s["tasks"]), 3)
        if base:
            s["input_vs_direct_pct"] = round(100 * (1 - s["input_tokens"] / max(1, base["input_tokens"])), 1)
            s["cost_vs_direct_pct"] = round(100 * (1 - s["cost_usd"] / max(1e-12, base["cost_usd"])), 1)
    return out


def write_html(report: dict[str, Any], path: Path) -> None:
    summary = report["summary"]
    max_cost = max((s["cost_usd"] for s in summary.values()), default=1) or 1
    bars = "".join(
        f"<tr><td>{html.escape(k)}</td><td class=n>{s['input_tokens']:,}</td><td class=n>{s['output_tokens']:,}</td>"
        f"<td class=n>{s['tool_calls']}</td><td class=n>${s['cost_usd']:.4f}</td>"
        f"<td class=n>{s.get('cost_vs_direct_pct', 0):+.1f}%</td><td class=n>{s['success_rate']:.0%}</td>"
        f"<td><div class=bar style='width:{max(2, int(260 * s['cost_usd'] / max_cost))}px'></div></td></tr>"
        for k, s in summary.items())
    proj = "".join(
        f"<tr><td class=n>{r['tools']}</td><td class=n>{r['direct_definition_tokens']:,}</td>"
        f"<td class=n>{r['gateway_definition_tokens']:,}</td><td class=n>{r['saved_per_request']:,}</td>"
        f"<td class=n>${r['saved_usd_per_1k_requests']:.2f}</td></tr>"
        for r in report.get("catalog_projection", []))
    doc = f"""<!DOCTYPE html><html lang=en><head><meta charset=utf-8><title>MCP Gateway benchmark</title>
<style>body{{font:14px/1.5 system-ui,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;color:#1f2328}}
table{{border-collapse:collapse;width:100%;margin:1rem 0}}th,td{{padding:.4rem .6rem;border-bottom:1px solid #d0d7de;
text-align:left}}.n{{text-align:right;font-variant-numeric:tabular-nums}}.bar{{height:10px;background:#3b6fd8;
border-radius:2px}}code{{background:#f6f8fa;padding:0 .3rem}}</style></head><body>
<h1>Direct tool exposure vs dynamic discovery</h1>
<p>Mode <code>{html.escape(report['mode'])}</code>, pricing model <code>{html.escape(report['pricing_model'])}</code>
(${report['price_in']}/MTok in, ${report['price_out']}/MTok out), {report['tasks']} tasks,
{report['tools_visible']} upstream tools. Generated {html.escape(report['generated_at'])}.</p>
<table><tr><th>Strategy</th><th class=n>Input tokens</th><th class=n>Output tokens</th><th class=n>Tool calls</th>
<th class=n>Cost</th><th class=n>vs direct</th><th class=n>Success</th><th>Cost</th></tr>{bars}</table>
<h2>Tool-definition overhead as the catalog grows</h2>
<p>Per request, before any conversation history. Direct exposure grows linearly with the catalog;
the gateway stays constant.</p>
<table><tr><th class=n>Tools</th><th class=n>Direct definitions</th><th class=n>Gateway definition</th>
<th class=n>Saved / request</th><th class=n>Saved / 1k requests</th></tr>{proj}</table>
<p>Full per-task data: <code>benchmark.json</code>.</p></body></html>"""
    path.write_text(doc)


async def run(args: argparse.Namespace) -> dict[str, Any]:
    from mcp_gateway.container import get_container
    from mcp_gateway.registry.sync import sync_registry

    c = get_container()
    if not c.store.list_tools():
        await sync_registry(c.config, c.store, c.upstreams, c.index, c.counter)
    if not c.gateway.gateway_def_tokens:
        c.gateway.gateway_def_tokens = c.counter.count_tool(
            {"name": TOOL_NAME, "description": TOOL_DESCRIPTION, "input_schema": TOOL_SCHEMA})
    model_key = args.model if args.model in c.config.pricing else c.config.pricing_model
    price = c.config.pricing[model_key]
    tasks = load_tasks(args.tasks, args.limit)
    visible, baseline = c.gateway.visible(_admin())
    report: dict[str, Any] = {"mode": args.mode, "pricing_model": model_key, "price_in": price.input_per_mtok,
                              "price_out": price.output_per_mtok, "tasks": len(tasks), "tools_visible": len(visible),
                              "direct_definition_tokens": baseline, "gateway_definition_tokens":
                              c.gateway.gateway_def_tokens, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    if args.mode == "simulate":
        per_task = [await simulate_task(c, t, price.input_per_mtok, price.output_per_mtok) for t in tasks]
        flat = [r | {"task": t["task"]} for t in per_task for r in t["results"]]
        report["per_task"] = per_task
        report["summary"] = _summarize(flat, "strategy")
        avg = baseline / max(1, len(visible))
        report["catalog_projection"] = catalog_projection(avg, c.gateway.gateway_def_tokens, price.input_per_mtok)
    else:
        client = _client(args.provider, c.settings.aws_region)
        rows = []
        for t in tasks:
            for mode in ("direct", "direct_cached", "dynamic"):
                rows.append(await run_llm_task(c, client, args, t, mode, price.input_per_mtok, price.output_per_mtok))
                print(f"{t['id']:<4} {mode:<14} ok={rows[-1]['success']!s:<5} calls={rows[-1]['tool_calls']:<3} "
                      f"in={rows[-1]['total_input_tokens']:<7} ${rows[-1]['cost_usd']:.4f} {rows[-1]['stop_reason']}")
        report["runs"] = rows
        report["summary"] = _summarize(rows, "mode")
        report["model"] = args.model
        report["provider"] = args.provider
    return report


def main(args: argparse.Namespace) -> None:
    report = asyncio.run(run(args))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = "benchmark" if args.mode == "simulate" else "benchmark_llm"
    (out / f"{stem}.json").write_text(json.dumps(report, indent=2, default=str))
    write_html(report, out / f"{stem}.html")
    print(f"\n{report['tasks']} tasks, {report['tools_visible']} tools "
          f"({report['direct_definition_tokens']:,} definition tokens direct vs "
          f"{report['gateway_definition_tokens']:,} via gateway), pricing {report['pricing_model']}")
    print(f"{'strategy':<16}{'input tok':>11}{'output':>9}{'calls':>7}{'cost $':>10}{'vs direct':>11}{'success':>9}")
    for k, s in report["summary"].items():
        print(f"{k:<16}{s['input_tokens']:>11,}{s['output_tokens']:>9,}{s['tool_calls']:>7}{s['cost_usd']:>10.4f}"
              f"{s.get('cost_vs_direct_pct', 0):>+10.1f}%{s['success_rate']:>9.0%}")
    print(f"report: {out / (stem + '.html')}")


if __name__ == "__main__":
    import sys

    from mcp_gateway.cli import build_parser

    main(build_parser().parse_args(["bench", *sys.argv[1:]]))
