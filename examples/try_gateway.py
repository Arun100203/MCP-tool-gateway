"""Smoke-test a running gateway: search, describe, execute, and a long-running job.

Usage:  .venv/bin/python examples/try_gateway.py [URL]      (default http://127.0.0.1:$PORT/mcp, PORT=8080)
The API key is read from MGW_DEV_API_KEY (environment first, then .env).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


def api_key() -> str:
    key = os.environ.get("MGW_DEV_API_KEY")
    if not key and Path(".env").exists():
        for line in Path(".env").read_text().splitlines():
            if line.startswith("MGW_DEV_API_KEY="):
                key = line.split("=", 1)[1].strip()
    if not key:
        sys.exit("MGW_DEV_API_KEY is not set (environment or .env)")
    return key


async def main(url: str) -> None:
    health = httpx2.get(url.rsplit("/mcp", 1)[0] + "/health", follow_redirects=False)
    if health.status_code != 200 or '"ok":true' not in health.text.replace(" ", ""):
        sys.exit(f"No MCP gateway at {url}: /health returned {health.status_code}. Another program may be using "
                 "this port; start the gateway with `make dev PORT=8090` and run "
                 "`PORT=8090 .venv/bin/python examples/try_gateway.py`.")
    async with httpx2.AsyncClient(headers={"x-api-key": api_key()}) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:

            async def gw(**args):
                result = await client.call_tool("tool_gateway", args)
                return json.loads(result.content[0].text)

            print("tools exposed: ", [t.name for t in (await client.list_tools()).tools])

            found = await gw(action="search", query="list failing CI workflow runs", top_k=3)
            print("search:        ", [r["tool"] for r in found["results"]])

            schema = await gw(action="describe", tools=["devtools.list_workflow_runs"])
            code = await gw(action="code", code="t = call('data.list_tables', {})['tables']\n"
                                                "print([x['name'] for x in t if x['rows'] > 1000000])")
            print("code:          ", code["structured"], code["meta"]["calls"])

            print("describe:      ", list(schema["tools"][0]["input_schema"]["properties"]))

            run = await gw(action="execute", tool="devtools.list_workflow_runs",
                           arguments={"repo": "acme/payments-api", "status": "failure"})
            print("execute:        ok =", run["ok"], "| result tokens =", run["meta"].get("tokens"))

            job = (await gw(action="execute", tool="data.run_backfill",
                            arguments={"table": "analytics.orders", "start_date": "2026-01-01",
                                       "end_date": "2026-01-31", "duration_s": 2}))["job"]
            print("long job:       submitted", job["job_id"], job["status"])
            for _ in range(40):
                status = (await gw(action="job", job_id=job["job_id"]))["job"]
                if status["status"] not in ("QUEUED", "DISPATCHED", "RUNNING"):
                    break
                await asyncio.sleep(0.5)
            print("                finished", status["status"])


if __name__ == "__main__":
    default_url = f"http://127.0.0.1:{os.environ.get('PORT', '8080')}/mcp"
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else default_url))
