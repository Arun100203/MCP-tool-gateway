"""Over-the-wire tests: a real MCP client talks to the gateway over Streamable HTTP with an API key."""

from __future__ import annotations

import asyncio
import json
import socket
import threading

import httpx
import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from mcp_gateway.server import TOOL_NAME, build_app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def served(container):
    raw_key, _ = container.auth.api_keys.create("default", "http-test", ["engineer"])
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(build_app(lambda: container), host="127.0.0.1", port=port,
                                           log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    yield f"http://127.0.0.1:{port}", raw_key
    server.should_exit = True
    t.join(5)


async def test_single_tool_exposed_and_full_flow(served, container):
    base, key = served
    async with httpx2.AsyncClient(headers={"x-api-key": key}) as http:
        async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as client:
            tools = (await client.list_tools()).tools
            assert [t.name for t in tools] == [TOOL_NAME]
            assert len(json.dumps(tools[0].input_schema)) < 1500  # compact hand-written schema
            res = await client.call_tool(TOOL_NAME, {"action": "search", "query": "send an email"})
            payload = json.loads(res.content[0].text)
            assert not res.is_error and payload["results"][0]["tool"] == "workspace.email_send"
            res = await client.call_tool(TOOL_NAME, {"action": "execute", "tool": "workspace.email_send",
                                                     "arguments": {"to": ["a@example.com"], "subject": "hi",
                                                                   "body": "hello"}})
            assert not res.is_error and json.loads(res.content[0].text)["ok"] is True
            res = await client.call_tool(TOOL_NAME, {"action": "execute", "tool": "workspace.email_send",
                                                     "arguments": {"subject": 3}})
            assert res.is_error and json.loads(res.content[0].text)["error"]["code"] == "invalid_arguments"


async def test_auth_required_and_health_public(served):
    base, _ = served
    async with httpx.AsyncClient() as http:
        assert (await http.get(f"{base}/health")).json()["ok"] is True
        r = await http.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer")
        r = await http.post(f"{base}/mcp", headers={"x-api-key": "mgw_bad_keykeykeykeykeykey"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401


async def test_savings_endpoint(served):
    base, key = served
    async with httpx.AsyncClient(headers={"authorization": f"Bearer {key}"}) as http:
        r = await http.get(f"{base}/v1/savings?days=1")
        body = r.json()
        assert r.status_code == 200
        assert body["catalog"]["tools_visible"] > 40
        assert body["catalog"]["tokens_if_all_exposed_directly"] > 10 * body["catalog"]["gateway_tool_tokens"]
        r = await http.post(f"{base}/v1/admin/sync")
        assert r.status_code == 403  # engineer is not an admin


def _apigw_event(body: dict, headers: dict | None = None) -> dict:
    h = {"content-type": "application/json", "accept": "application/json, text/event-stream",
         "host": "abc.execute-api.us-east-1.amazonaws.com", **(headers or {})}
    return {"version": "2.0", "routeKey": "$default", "rawPath": "/mcp", "rawQueryString": "", "headers": h,
            "requestContext": {"http": {"method": "POST", "path": "/mcp", "sourceIp": "1.2.3.4",
                                        "protocol": "HTTP/1.1"}, "stage": "$default", "requestId": "r1",
                               "domainName": "abc.execute-api.us-east-1.amazonaws.com"},
            "body": json.dumps(body), "isBase64Encoded": False}


def test_lambda_handler_survives_multiple_invocations(monkeypatch, container):
    from mcp_gateway.entrypoints import aws

    monkeypatch.setattr("mcp_gateway.server.get_container", lambda: container)
    monkeypatch.setattr(aws, "_mangum", None)
    from mangum import Mangum

    app = build_app(lambda: container)
    aws._start_lifespan_once(app)
    aws._mangum = Mangum(app, lifespan="off", api_gateway_base_path="/")
    key, _ = container.auth.api_keys.create("default", "lambda", ["engineer"])
    hdr = {"x-api-key": key, "mcp-protocol-version": "2025-06-18"}
    for i in range(3):
        r = aws.http_handler(_apigw_event({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
            "name": TOOL_NAME, "arguments": {"action": "search", "query": "list slack channels"}}}, hdr), None)
        assert r["statusCode"] == 200, r
        result = json.loads(r["body"])["result"]
        assert json.loads(result["content"][0]["text"])["results"][0]["tool"] == "workspace.slack_list_channels"
    r = aws.http_handler(_apigw_event({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}), None)
    assert r["statusCode"] == 401
