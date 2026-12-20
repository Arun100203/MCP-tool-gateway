"""The gateway must not hold `subscriptions/listen` open: in Lambda that runs until the function times out."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from mcp_gateway.server import build_app


@pytest.fixture
def client(container):
    app = build_app(lambda: container)
    with TestClient(app) as c:
        yield c


def test_subscriptions_listen_is_answered_immediately(client, container):
    raw, _ = container.auth.api_keys.create("default", "t", ["engineer"])
    headers = {"x-api-key": raw, "content-type": "application/json", "accept": "application/json, text/event-stream",
               "mcp-protocol-version": "2026-07-28", "mcp-method": "subscriptions/listen"}
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "0"},
            "io.modelcontextprotocol/clientCapabilities": {}}
    body = {"jsonrpc": "2.0", "id": 5, "method": "subscriptions/listen",
            "params": {"_meta": meta, "notifications": {"toolsListChanged": True}}}
    r = client.post("/mcp", json=body, headers=headers)
    assert r.status_code in (200, 404)
    assert "-32601" in r.text or "Method not found" in r.text
