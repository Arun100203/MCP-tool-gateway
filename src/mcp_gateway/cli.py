"""mcp-gateway command line: serve, sync, keys, tools, search, jobs, savings, eval, bench."""

from __future__ import annotations

import argparse
import asyncio
import fnmatch
import json
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _container() -> Any:
    from mcp_gateway.container import get_container

    return get_container()


def _admin() -> Any:
    from mcp_gateway.models import Principal

    return Principal(subject="cli-admin", tenant="default", roles=["admin", "default"], auth_method="cli")


async def _ensure_index(c: Any) -> None:
    """Local in-memory backend: the CLI process has an empty store, so sync first."""
    if c.settings.backend == "local" and not c.settings.dynamodb_endpoint and not c.store.list_tools():
        from mcp_gateway.registry.sync import sync_registry

        await sync_registry(c.config, c.store, c.upstreams, c.index, c.counter)


def cmd_serve(a: argparse.Namespace) -> None:
    from mcp_gateway.entrypoints.local import serve

    os.environ.setdefault("MGW_PUBLIC_URL", f"http://127.0.0.1:{a.port}")
    serve(a.host, a.port)


def cmd_sync(a: argparse.Namespace) -> None:
    from mcp_gateway.registry.sync import sync_registry

    c = _container()
    report = asyncio.run(sync_registry(c.config, c.store, c.upstreams, c.index, c.counter,
                                       a.servers.split(",") if a.servers else None))
    _print(report.model_dump())


def cmd_keys(a: argparse.Namespace) -> None:
    c = _container()
    if not c.auth.api_keys:
        sys.exit("API key auth is not enabled (MGW_AUTH_MODE)")
    if a.keys_cmd == "create":
        raw, rec = c.auth.api_keys.create(a.tenant, a.subject, a.roles.split(","), a.ttl_days, a.description)
        _print({"api_key": raw, "key_id": rec.key_id, "tenant": rec.tenant, "roles": rec.roles,
                "note": "store this key now; only its hash is kept"})
    elif a.keys_cmd == "list":
        _print([r.model_dump(exclude={"key_hash"}) for r in c.store.list_keys(a.tenant)])
    elif a.keys_cmd == "revoke":
        _print({"revoked": c.auth.api_keys.revoke(a.key_id)})


def cmd_connections(a: argparse.Namespace) -> None:
    from mcp_gateway.auth.connections import User

    _print({"disconnected": _container().connections.disconnect_all(User(a.tenant, a.subject))})


def cmd_tools(a: argparse.Namespace) -> None:
    from mcp_gateway.registry.sync import approve_tool

    c = _container()
    asyncio.run(_ensure_index(c))
    if a.tools_cmd == "list":
        tools = c.store.list_tools()
        if a.quarantined:
            tools = [t for t in tools if t.quarantined]
        _print([{"id": t.id, "tokens_full": t.tokens_full, "read_only": t.read_only, "destructive": t.destructive,
                 "quarantined": t.quarantined, "reason": t.quarantine_reason or None} for t in tools])
        print(f"# {len(tools)} tools, {sum(t.tokens_full for t in tools)} tokens if all exposed directly",
              file=sys.stderr)
    elif a.tools_cmd == "approve":
        ids = [t.id for t in c.store.list_tools() if t.quarantined and fnmatch.fnmatchcase(t.id, a.tool_id)]
        _print([approve_tool(c.store, i).model_dump(include={"id", "quarantined", "approved_hash"}) for i in ids])
        print("# run a sync to make them searchable", file=sys.stderr)


def cmd_search(a: argparse.Namespace) -> None:
    c = _container()

    async def run() -> Any:
        await _ensure_index(c)
        payload, _ = await c.gateway.handle(_admin(), {"action": "search", "query": a.query, "top_k": a.top_k,
                                                       "include_schema": a.schema})
        return payload

    _print(asyncio.run(run()))


def cmd_jobs(a: argparse.Namespace) -> None:
    c = _container()
    if a.jobs_cmd == "list":
        _print([j.public() | {"created_at": j.created_at} for j in c.store.list_jobs(a.tenant, a.limit)])
    elif a.jobs_cmd == "show":
        j = c.store.get_job(a.job_id)
        _print(j.model_dump(exclude={"arguments"}) if j else {"error": "not found"})
    elif a.jobs_cmd == "sweep":
        _print({"changed": c.jobs.sweep()})


def cmd_savings(a: argparse.Namespace) -> None:
    c = _container()
    _print(c.meter.report(a.tenant, a.days))


def cmd_eval(a: argparse.Namespace) -> None:
    from eval.retrieval_eval import main as retrieval_main

    retrieval_main(a)


def cmd_bench(a: argparse.Namespace) -> None:
    from eval.benchmark import main as bench_main

    bench_main(a)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mcp-gateway", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the gateway locally (uvicorn)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    s.set_defaults(fn=cmd_serve)

    s = sub.add_parser("sync", help="discover upstream tools and rebuild the search index")
    s.add_argument("--servers", help="comma-separated subset")
    s.set_defaults(fn=cmd_sync)

    s = sub.add_parser("keys", help="manage API keys")
    ks = s.add_subparsers(dest="keys_cmd", required=True)
    k = ks.add_parser("create")
    k.add_argument("--tenant", default="default")
    k.add_argument("--subject", required=True)
    k.add_argument("--roles", default="default")
    k.add_argument("--ttl-days", type=int, default=None)
    k.add_argument("--description", default="")
    k = ks.add_parser("list")
    k.add_argument("--tenant")
    k = ks.add_parser("revoke")
    k.add_argument("key_id")
    s.set_defaults(fn=cmd_keys)

    s = sub.add_parser("connections", help="people's own upstream accounts")
    cs = s.add_subparsers(dest="connections_cmd", required=True)
    k = cs.add_parser("remove", help="delete every stored credential of one person (offboarding)")
    k.add_argument("--tenant", default="default")
    k.add_argument("--subject", required=True)
    s.set_defaults(fn=cmd_connections)

    s = sub.add_parser("tools", help="inspect the registry")
    ts = s.add_subparsers(dest="tools_cmd", required=True)
    t = ts.add_parser("list")
    t.add_argument("--quarantined", action="store_true")
    t = ts.add_parser("approve", help="accept a quarantined tool's current description/schema")
    t.add_argument("tool_id")
    s.set_defaults(fn=cmd_tools)

    s = sub.add_parser("search", help="search tools as an admin (debugging)")
    s.add_argument("query")
    s.add_argument("--top-k", type=int, default=5)
    s.add_argument("--schema", action="store_true")
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("jobs", help="inspect background jobs")
    js = s.add_subparsers(dest="jobs_cmd", required=True)
    j = js.add_parser("list")
    j.add_argument("--tenant", default="default")
    j.add_argument("--limit", type=int, default=20)
    j = js.add_parser("show")
    j.add_argument("job_id")
    js.add_parser("sweep")
    s.set_defaults(fn=cmd_jobs)

    s = sub.add_parser("savings", help="token and cost savings report")
    s.add_argument("--tenant")
    s.add_argument("--days", type=int, default=7)
    s.set_defaults(fn=cmd_savings)

    s = sub.add_parser("eval", help="offline retrieval accuracy (top-1, recall@k, MRR, nDCG)")
    s.add_argument("--dataset", default="eval/datasets/queries.jsonl")
    s.add_argument("--k", type=int, default=5)
    s.add_argument("--min-recall-at-3", type=float, default=0.0, help="exit 1 below this (CI gate)")
    s.add_argument("--out", default="eval/reports/retrieval.json")
    s.set_defaults(fn=cmd_eval)

    s = sub.add_parser("bench", help="direct exposure vs dynamic discovery comparison")
    s.add_argument("--tasks", default="eval/datasets/tasks.jsonl")
    s.add_argument("--mode", choices=["simulate", "llm"], default="simulate",
                   help="simulate: free, deterministic token math; llm: real Claude runs (costs money)")
    s.add_argument("--provider", choices=["anthropic", "bedrock"], default="anthropic")
    s.add_argument("--model", default="claude-opus-5-5")
    s.add_argument("--effort", default="medium")
    s.add_argument("--limit", type=int, default=0, help="only the first N tasks")
    s.add_argument("--out", default="eval/reports")
    s.set_defaults(fn=cmd_bench)
    return p


def main(argv: list[str] | None = None) -> None:
    # The project root holds eval/ and the in-process example servers (examples/); make them importable.
    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    # Settings read .env themselves, but secret refs such as env:MGW_API_KEY_PEPPER are resolved from the process
    # environment; load .env into it (real environment variables win) so a copied .env.example works as is.
    load_dotenv(Path.cwd() / ".env", override=False)
    args = build_parser().parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
