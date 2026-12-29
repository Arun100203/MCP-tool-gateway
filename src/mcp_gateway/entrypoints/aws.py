"""AWS entry points. One container image, one handler per function (set via the Lambda image CMD override).

    mcp_gateway.entrypoints.aws.http_handler        API Gateway HTTP API -> MCP server (Mangum)
    mcp_gateway.entrypoints.aws.authorizer_handler  API Gateway Lambda authorizer (API keys, cached 5 min)
    mcp_gateway.entrypoints.aws.worker_handler      SQS -> run or dispatch a job (partial batch failures)
    mcp_gateway.entrypoints.aws.notifier_handler    SNS job events -> signed webhook POST
    mcp_gateway.entrypoints.aws.sweeper_handler     EventBridge schedule -> detect stuck jobs
    mcp_gateway.entrypoints.aws.sync_handler        EventBridge schedule / manual -> registry sync
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from mcp_gateway.container import get_container, webhook_secret
from mcp_gateway.errors import GatewayError
from mcp_gateway.jobs.webhook import deliver
from mcp_gateway.logging import configure_logging, get_logger, log_event
from mcp_gateway.models import JobEvent

log = get_logger(__name__)
_mangum = None
_authn = None


def _run(coro: Any) -> Any:
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    if loop.is_closed():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


def _start_lifespan_once(app: Any) -> None:
    """Start the ASGI lifespan once per Lambda container on the loop Mangum reuses.

    The MCP session manager can only be started once per instance, so Mangum's per-invocation lifespan cannot be
    used. Background tasks created here stay on the loop and resume on every later invocation (Lambda freezes the
    process between invocations). Shutdown is never sent: the container is simply discarded by Lambda.
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    started = asyncio.Event()
    failed: list[str] = []
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    queue.put_nowait({"type": "lifespan.startup"})

    async def receive() -> dict[str, Any]:
        return await queue.get()  # after startup this waits forever: no shutdown in Lambda

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "lifespan.startup.failed":
            failed.append(str(message.get("message")))
        if message["type"] in ("lifespan.startup.complete", "lifespan.startup.failed"):
            started.set()

    scope = {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"}, "state": {}}
    loop.create_task(app(scope, receive, send))
    loop.run_until_complete(started.wait())
    if failed:
        raise RuntimeError(f"ASGI lifespan startup failed: {failed[0]}")


def _get_mangum() -> Any:
    global _mangum
    if _mangum is None:
        from mangum import Mangum

        from mcp_gateway.server import build_app

        app = build_app()
        _start_lifespan_once(app)
        _mangum = Mangum(app, lifespan="off", api_gateway_base_path="/")
    return _mangum


def _request_summary(event: dict[str, Any]) -> dict[str, Any]:
    """Method, path and JSON-RPC method of an API Gateway v2 event, for one log line per request (no credentials)."""
    http = (event.get("requestContext") or {}).get("http") or {}
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    rpc = None
    body = event.get("body") or ""
    try:
        if event.get("isBase64Encoded"):
            import base64

            body = base64.b64decode(body).decode()
        msg = json.loads(body) if body else None
        rpc = ",".join(str(m.get("method")) for m in (msg if isinstance(msg, list) else [msg]) if isinstance(m, dict))
    except Exception:  # noqa: BLE001 - logging only
        rpc = "?"
    return {"method": http.get("method"), "path": http.get("path"), "rpc": rpc or None,
            "accept": headers.get("accept"), "protocol": headers.get("mcp-protocol-version")}


def http_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    log_event(log, "request", **_request_summary(event))
    return _get_mangum()(event, context)  # type: ignore[no-any-return]


def _get_authenticator() -> Any:
    """Only what the authorizer needs (settings, the DynamoDB key store, SSM). Building the whole Container here
    (embedder, index, upstreams, job clients) took longer than the authorizer timeout on a small Lambda."""
    global _authn
    if _authn is None:
        from mcp_gateway.auth import Authenticator
        from mcp_gateway.config import get_settings
        from mcp_gateway.secrets import SecretResolver
        from mcp_gateway.storage.aws import DynamoStore

        s = get_settings()
        configure_logging(s.log_level)
        _authn = Authenticator(s, DynamoStore(s.table_name, s.aws_region), SecretResolver(s.aws_region))
    return _authn


def authorizer_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """HTTP API Lambda authorizer, simple response format. API Gateway caches the answer per identity source."""
    # Only the header that API Gateway caches by: accepting x-api-key too would cache its owner under another value.
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items() if k.lower() == "authorization"}
    try:
        p = _get_authenticator().authenticate(headers)
    except GatewayError as e:
        log_event(log, "authorizer denied", reason=e.message)
        if _get_authenticator().is_login_token(headers):
            # A denial here becomes a 403, and clients renew an expired login only after a 401. Let the request through
            # without an identity: the app then checks the token itself and answers 401.
            return {"isAuthorized": True, "context": {}}
        return {"isAuthorized": False}
    return {"isAuthorized": True, "context": {"subject": p.subject, "tenant": p.tenant, "roles": ",".join(p.roles),
                                              "key_id": p.key_id or ""}}


def worker_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """SQS batch (size 1 recommended). Failed records are reported so only they are retried."""
    c = get_container()
    failures = []
    for record in event.get("Records", []):
        try:
            job_id = json.loads(record["body"])["job_id"]
            _run(c.jobs.process(job_id))
        except Exception as e:  # noqa: BLE001
            log_event(log, "worker record failed", error=repr(e)[:500], message_id=record.get("messageId"))
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}


def notifier_handler(event: dict[str, Any], context: Any) -> None:
    """SNS -> webhook. Raising makes Lambda retry the async invocation (2 retries), then the on-failure DLQ."""
    c = get_container()
    for record in event.get("Records", []):
        ev = JobEvent.model_validate_json(record["Sns"]["Message"])
        if not ev.callback_url:
            continue
        payload = ev.model_dump(mode="json", exclude={"callback_url", "result_key"})
        if ev.result_key:
            payload["result_url"] = c.blobs.presign(ev.result_key, expires_s=900)
        deliver(ev.callback_url, payload, webhook_secret(c.settings, c.secrets, ev.tenant),
                allowed_domains=c.config.tenant(ev.tenant).webhook_domains,
                allow_http=c.config.security.allow_http_webhooks)


def sweeper_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    changed = get_container().jobs.sweep()
    return {"changed": changed}


def sync_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    from mcp_gateway.registry.sync import sync_registry

    c = get_container()
    only = (event or {}).get("servers")
    report = _run(sync_registry(c.config, c.store, c.upstreams, c.index, c.counter, only))
    return report.model_dump()


def _prewarm() -> None:
    """Build per-function state during the Lambda init phase, which runs at full CPU and does not count against
    the handler timeout. Lambda sets _HANDLER to the image CMD. A failure here is retried lazily by the handler."""
    handler = os.environ.get("_HANDLER", "").rsplit(".", 1)[-1]
    try:
        if handler == "authorizer_handler":
            _get_authenticator()
        elif handler == "http_handler":
            _get_mangum()
    except Exception as e:  # noqa: BLE001
        log_event(log, "prewarm failed", handler=handler, error=repr(e)[:500])


_prewarm()
