from __future__ import annotations

import asyncio
import json

import mcp_types as types

from mcp_gateway.execution.normalizer import fit_to_budget, normalize
from mcp_gateway.metrics.tokens import EstimateTokenCounter
from mcp_gateway.models import JobStatus, Principal


async def wait_job(c, p, job_id, max_wait=15):
    for _ in range(int(max_wait / 0.1)):
        out, _ = await c.gateway.handle(p, {"action": "job", "job_id": job_id})
        if JobStatus(out["job"]["status"]).terminal:
            return out["job"]
        await asyncio.sleep(0.1)
    raise AssertionError("job did not finish")


async def test_registry_synced(container):
    tools = container.store.list_tools()
    assert len(tools) >= 45
    assert all(t.tokens_full > 0 for t in tools)
    assert container.index.current().size == len(tools)


async def test_search_describe_execute_flow(container, engineer):
    out, err = await container.gateway.handle(engineer, {"action": "search", "query": "run a sql query"})
    assert not err and out["results"][0]["tool"] == "data.run_sql_query"
    out, err = await container.gateway.handle(engineer, {"action": "describe", "tools": ["data.run_sql_query"]})
    schema = out["tools"][0]["input_schema"]
    assert "sql" in schema["properties"] and "title" not in schema
    out, err = await container.gateway.handle(engineer, {"action": "execute", "tool": "data.run_sql_query",
                                                         "arguments": {"sql": "select 1", "limit": 5}})
    assert not err and out["ok"] and out["meta"]["latency_ms"] >= 0
    report = container.meter.report(None, 1)
    assert report["tokens"]["saved"] > 0
    assert report["selection_accuracy"]["hit_at_1"] == 1.0


async def test_search_include_schema(container, engineer):
    out, _ = await container.gateway.handle(engineer, {"action": "search", "query": "create a calendar event",
                                                       "include_schema": True, "top_k": 2})
    assert out["top_schema"]["tool"] == "workspace.calendar_create_event"


async def test_invalid_arguments_rejected_before_upstream(container, engineer):
    out, err = await container.gateway.handle(engineer, {"action": "execute", "tool": "data.run_sql_query",
                                                         "arguments": {"limit": "many"}})
    assert err and out["error"]["code"] == "invalid_arguments" and "hint" in out


async def test_unknown_and_forbidden_tools(container, viewer):
    out, err = await container.gateway.handle(viewer, {"action": "execute", "tool": "nope.tool"})
    assert err and out["error"]["code"] == "not_found"
    out, err = await container.gateway.handle(viewer, {"action": "describe", "tools": ["devtools.delete_branch"]})
    assert err and out["error"]["code"] == "forbidden"
    out, _ = await container.gateway.handle(viewer, {"action": "search", "query": "delete a branch", "top_k": 10})
    assert "devtools.delete_branch" not in [r["tool"] for r in out["results"]]


async def test_destructive_requires_confirmation_and_role(container, engineer, viewer):
    req = {"action": "execute", "tool": "devtools.merge_pull_request", "arguments": {"repo": "a/b", "number": 1}}
    out, err = await container.gateway.handle(engineer, req)
    assert err and out["error"]["code"] == "confirmation_required"
    out, err = await container.gateway.handle(engineer, {**req, "confirm": True})
    assert not err and out["content"][0]["data"]["merged"] is True
    out, err = await container.gateway.handle(viewer, {**req, "confirm": True})
    assert err and out["error"]["code"] == "forbidden"


async def test_long_running_tool_becomes_job(container, engineer):
    out, err = await container.gateway.handle(engineer, {
        "action": "execute", "tool": "data.export_report", "arguments": {"query": "select *", "duration_s": 0.5},
        "idempotency_key": "exp-1"})
    assert not err and out["job"]["status"] == "QUEUED" and out["job"]["poll_after_s"] >= 15
    job_id = out["job"]["job_id"]
    # Same idempotency key: no second run
    again, _ = await container.gateway.handle(engineer, {
        "action": "execute", "tool": "data.export_report", "arguments": {"query": "select *", "duration_s": 0.5},
        "idempotency_key": "exp-1"})
    assert again["job"]["job_id"] == job_id and "note" in again
    job = await wait_job(container, engineer, job_id)
    assert job["status"] == "SUCCEEDED" and "summary" in job
    res, err = await container.gateway.handle(engineer, {"action": "job", "job_id": job_id, "op": "result"})
    assert not err and res["ok"]
    other = Principal(subject="x", tenant="other-tenant", roles=["engineer"])
    out, err = await container.gateway.handle(other, {"action": "job", "job_id": job_id})
    assert err and out["error"]["code"] == "not_found"


async def test_cancel_running_job(container, engineer):
    out, _ = await container.gateway.handle(engineer, {
        "action": "execute", "tool": "data.run_backfill", "mode": "async",
        "arguments": {"table": "t", "start_date": "2026-01-01", "end_date": "2026-01-31", "duration_s": 5}})
    job_id = out["job"]["job_id"]
    await asyncio.sleep(0.3)
    out, err = await container.gateway.handle(engineer, {"action": "job", "job_id": job_id, "op": "cancel"})
    assert not err and out["job"]["status"] == "CANCELLED"
    await asyncio.sleep(0.6)  # heartbeat notices and stops the upstream call
    assert container.store.get_job(job_id).status is JobStatus.CANCELLED


async def test_sync_timeout_moves_read_only_tool_to_job(container, engineer):
    container.settings.sync_timeout_s = 0.3
    rec = container.store.get_tool("data.data_quality_check")
    assert rec.read_only
    out, err = await container.gateway.handle(engineer, {
        "action": "execute", "tool": "devtools.run_workflow", "mode": "sync",
        "arguments": {"repo": "a/b", "workflow": "ci.yml", "duration_s": 1}})
    assert err and out["error"]["code"] == "timeout_retry_async"  # not read-only: never silently re-run
    # The tool is now known to be slow: auto mode goes async next time.
    out, err = await container.gateway.handle(engineer, {
        "action": "execute", "tool": "devtools.run_workflow",
        "arguments": {"repo": "a/b", "workflow": "ci.yml", "duration_s": 0.2}})
    assert not err and "job" in out
    await wait_job(container, engineer, out["job"]["job_id"])


async def test_sweeper_interrupts_stale_job(container, engineer):
    from mcp_gateway.models import Job

    job = Job(tenant="default", subject="eng-1", tool_id="data.run_backfill", status=JobStatus.RUNNING,
              started_at=1.0, heartbeat_at=1.0)
    container.store.create_job(job)
    assert job.job_id in container.jobs.sweep()
    assert container.store.get_job(job.job_id).status is JobStatus.INTERRUPTED
    events = container.jobs.notifier.events
    assert events[-1].event == "job.interrupted"


async def test_fargate_route_for_unknown_or_long_jobs(container, engineer):
    class FakeLauncher:
        launched: list[str] = []

        def launch(self, job_id):
            self.launched.append(job_id)
            return f"arn:aws:ecs:task/{job_id}"

        def stop(self, ref, reason):
            pass

    launcher = FakeLauncher()
    container.jobs.launcher = launcher
    container.jobs.dispatcher.handler = None  # dispatch manually below

    class NoopDispatcher:
        def dispatch(self, job_id):
            pass

    container.jobs.dispatcher = NoopDispatcher()
    out, _ = await container.gateway.handle(engineer, {
        "action": "execute", "tool": "data.run_backfill", "mode": "async",
        "arguments": {"table": "t", "start_date": "a", "end_date": "b", "duration_s": 0.1}})
    job_id = out["job"]["job_id"]
    await container.jobs.process(job_id)
    job = container.store.get_job(job_id)
    assert job.status is JobStatus.DISPATCHED and job.runner == "fargate" and launcher.launched == [job_id]
    await container.jobs.process(job_id)  # SQS redelivery: must not launch twice
    assert launcher.launched == [job_id]
    done = await container.jobs.execute(job_id, runner="fargate")  # what the Fargate task runs
    assert done.status is JobStatus.SUCCEEDED


def test_normalizer_and_budget():
    big = [{"id": i, "name": f"row {i}", "payload": "x" * 50} for i in range(500)]
    raw = types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(big))], is_error=False)
    res = normalize("t.x", raw)
    assert res.ok and res.content[0]["type"] == "json"
    counter = EstimateTokenCounter()
    trimmed, original = fit_to_budget(res, counter, 1000)
    assert original > 5000 and trimmed.meta["truncated"] and trimmed.meta["tokens"] <= 1100
    assert trimmed.content[0]["data"][-1]["_truncated"].endswith("more items")
    err = normalize("t.x", types.CallToolResult(content=[types.TextContent(type="text", text="boom")], is_error=True))
    assert not err.ok and err.error.code == "tool_error" and "boom" in err.error.message


async def test_multi_intent_search_honors_top_k_and_finds_each_step(container, engineer):
    out, _ = await container.gateway.handle(engineer, {
        "action": "search", "query": "find the failing CI build and then notify the team on slack", "top_k": 4})
    ids = [r["tool"] for r in out["results"]]
    assert len(ids) == 4  # top_k honored even when results are interleaved from two sub-queries
    # each intent contributes its tools: the build lookup and the Slack notification are both offered
    assert "workspace.slack_send_message" in ids[:2]
    assert "devtools.list_workflow_runs" in ids
