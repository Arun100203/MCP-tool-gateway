"""action=code through the gateway: savings, permissions, limits and errors."""

from __future__ import annotations

import time

import anyio
import mcp_types as types
import pytest

from mcp_gateway.models import Principal, ToolRecord
from tests.conftest import make_settings


async def code(c, p, script, **kw):
    return await c.gateway.handle(p, {"action": "code", "code": script, **kw})


async def test_filters_result_and_counts_savings(container, engineer):
    out, err = await code(container, engineer,
                          "t = call('data.list_tables')['tables']\n"
                          "print([x['name'] for x in t if x['rows'] > 1000000])")
    assert not err and out["structured"] == ["orders", "payments"]
    assert out["meta"]["calls"] == {"data.list_tables": 1}
    report = container.meter.report("default", 1)
    assert report["by_action"]["code"] == 1 and report["tokens"]["saved"] > 0


async def test_call_many_keeps_order_and_runs_in_parallel(container, engineer, monkeypatch):
    async def slow(server, name, args, timeout_s, retry_safe=False, progress=None, user=None):
        await anyio.sleep(0.3)
        return types.CallToolResult(content=[], structured_content={"schema": args["schema"]})

    monkeypatch.setattr(container.upstreams, "call_tool", slow)
    t = time.monotonic()
    out, err = await code(container, engineer,
                          "r = call_many([['data.list_tables', {'schema': f's{i}'}] for i in range(5)])\n"
                          "print([x['schema'] for x in r])")
    assert not err and out["structured"] == ["s0", "s1", "s2", "s3", "s4"]
    assert time.monotonic() - t < 1.0


@pytest.mark.parametrize(("script", "message"), [
    ("call('devtools.merge_pull_request', {'repo': 'a/b', 'number': 1})", "read-only"),
    ("call('devtools.create_branch', {'repo': 'a/b', 'name': 'x'})", "read-only"),
    ("call('nope.tool')", "not_found"),
    ("call('data.list_tables', {'schema': 5})", "invalid_arguments"),
    ("call('data.list_tables', 'x')", "use call("),
    ("call_many('x')", "use call_many("),
    ("for i in range(99):\n    call('data.list_tables')", "too many tool calls"),
    ("import os", "not supported"),
    ("", "code needs"),
])
async def test_rejected(container, engineer, script, message):
    out, err = await code(container, engineer, script)
    assert err and message in out["error"]["message"]


async def test_role_and_quarantine_apply_inside_code(container, viewer, engineer):
    container.config.roles["default"].deny.append("data.*")
    out, err = await code(container, viewer, "call('data.list_tables')")
    assert err and "forbidden" in out["error"]["message"]
    rec: ToolRecord = container.store.get_tool("data.list_tables")
    container.store.put_tools([rec.model_copy(update={"quarantined": True, "quarantine_reason": "changed"})])
    out, err = await code(container, engineer, "call('data.list_tables')")
    assert err and "quarantined" in out["error"]["message"]


async def test_every_inner_call_counts_against_the_rate_limit(container, engineer):
    container.config.tenants["default"].rate_limit_per_min = 4
    out, err = await code(container, engineer, "for i in range(10):\n    call('data.list_tables')")
    assert err and "rate_limited" in out["error"]["message"]


async def test_slow_tool_stops_at_the_time_limit(container, engineer, monkeypatch):
    monkeypatch.setattr(container.gateway, "s", make_settings(code_timeout_s=0.5))

    async def slow(server, name, args, timeout_s, retry_safe=False, progress=None, user=None):
        from mcp_gateway.errors import UpstreamTimeoutError

        try:
            with anyio.fail_after(timeout_s):
                await anyio.sleep(30)
        except TimeoutError:
            raise UpstreamTimeoutError("too slow") from None

    monkeypatch.setattr(container.upstreams, "call_tool", slow)
    t = time.monotonic()
    out, err = await code(container, engineer, "call('data.list_tables')")
    assert err and "timeout" in out["error"]["message"] and time.monotonic() - t < 3


async def test_can_be_disabled_and_output_is_trimmed(container, engineer, monkeypatch):
    out, err = await code(container, engineer, "print(['x' * 50 for i in range(1000)])", max_tokens=200)
    assert not err and out["meta"]["truncated"] and out["meta"]["tokens"] < 400
    monkeypatch.setattr(container.gateway, "s", make_settings(code_enabled=False))
    out, err = await code(container, engineer, "1")
    assert err and out["error"]["code"] == "forbidden"


async def test_search_hints_are_indexed_but_never_shown(container, engineer):
    from mcp_gateway.config import ToolOverride
    from mcp_gateway.registry.sync import sync_registry

    container.config.upstream("data").tools["list_tables"] = ToolOverride(search_hints="zebra catalogue")
    report = await sync_registry(container.config, container.store, container.upstreams, container.index,
                                 container.counter)
    assert report.embedded == 1 and not report.quarantined  # only the changed tool; hints do not break pinning
    out, _ = await container.gateway.handle(engineer, {"action": "search", "query": "zebra catalogue"})
    assert out["results"][0]["tool"] == "data.list_tables" and "zebra" not in str(out)
    out, _ = await container.gateway.handle(engineer, {"action": "describe", "tools": ["data.list_tables"]})
    assert "zebra" not in str(out)


async def test_read_only_upstream_registers_only_read_only_tools(container):
    from mcp_gateway.registry.sync import sync_registry

    container.config.upstream("workspace").read_only = True
    await sync_registry(container.config, container.store, container.upstreams, container.index, container.counter)
    tools = [t for t in container.store.list_tools() if t.server == "workspace"]
    assert tools and all(t.read_only for t in tools)
    assert container.store.get_tool("workspace.slack_send_message") is None


def test_aws_config_personal_servers_are_read_only_and_never_shared():
    from mcp_gateway.config import load_gateway_config

    cfg = load_gateway_config("config/gateway.aws.yaml")
    personal = {u.name: u for u in cfg.upstreams if u.user_auth}
    assert {n for n, u in personal.items() if u.enabled} == {
        "github", "atlassian", "datadog", "postman", "gmail", "drive", "docs", "sheets", "slides", "calendar"}
    assert all(u.read_only for u in personal.values())
    public = [u for u in cfg.upstreams if u.enabled and not u.user_auth and not u.aws_auth]
    assert {u.name for u in public} == {"awsdocs", "mslearn", "context7"}
    assert all(u.read_only and not u.headers for u in public)  # no shared credential anywhere
    by_role = [u for u in cfg.upstreams if u.enabled and u.aws_auth]
    assert [u.name for u in by_role] == ["aws"] and by_role[0].read_only and not by_role[0].headers
    assert not any(r.allow_destructive for n, r in cfg.roles.items() if n != "admin")


async def test_aws_config_gives_tools_only_to_people_in_a_group(container):
    from mcp_gateway.auth import Policy
    from mcp_gateway.config import load_gateway_config

    cfg = load_gateway_config("config/gateway.aws.yaml")
    sample = container.store.list_tools()[0]
    tools = [sample.model_copy(update={"id": f"{u.name}.get_thing", "server": u.name, "quarantined": False,
                                       "disabled": False}) for u in cfg.upstreams if u.enabled]

    def seen(*roles: str) -> set[str]:
        p = Principal(subject="p", tenant="default", roles=list(roles))
        return {x.server for x in tools if Policy(cfg).can_see(p, x)}

    assert seen("default") == set()
    assert seen("default", "engineer") == seen("default", "admin") == {u.name for u in cfg.upstreams if u.enabled}
