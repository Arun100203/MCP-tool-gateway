"""The MCP server: exactly one tool (`tool_gateway`) over stateless Streamable HTTP, plus a few REST endpoints.

ASGI stack:  AuthMiddleware -> Starlette app from MCPServer (POST /mcp, GET /health, /v1/*)
"""

from __future__ import annotations

import json
from typing import Any, Literal

import mcp_types as types
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp_gateway import __version__
from mcp_gateway.auth import current_principal
from mcp_gateway.container import Container, get_container
from mcp_gateway.errors import AuthError, GatewayError
from mcp_gateway.logging import audit, get_logger, log_event
from mcp_gateway.metrics.tokens import tool_definition

log = get_logger(__name__)

TOOL_NAME = "tool_gateway"
TOOL_DESCRIPTION = (
    "One gateway to every organization tool. Steps: 1) action=search, query='what you want to do' -> tool ids. "
    "2) action=describe, tools=[id] -> input schema. 3) action=execute, tool=id, arguments={...}. "
    "Long-running tools return a job: action=job, job_id, op=status|result|cancel (wait poll_after_s between "
    "status checks). Destructive tools need confirm=true, only after the user agreed. "
    "Tip: search with include_schema=true also returns the top tool's schema."
)
# Hand-written compact schema: the auto-generated one (anyOf/null/title noise) costs ~2x the tokens.
TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["search", "describe", "execute", "job"]},
        "query": {"type": "string", "description": "search: natural-language task"},
        "top_k": {"type": "integer", "minimum": 1, "maximum": 10},
        "include_schema": {"type": "boolean"},
        "tools": {"type": "array", "items": {"type": "string"}, "maxItems": 3, "description": "describe: tool ids"},
        "tool": {"type": "string", "description": "execute: tool id"},
        "arguments": {"type": "object", "description": "execute: tool input"},
        "mode": {"type": "string", "enum": ["auto", "sync", "async"]},
        "confirm": {"type": "boolean"},
        "idempotency_key": {"type": "string"},
        "callback_url": {"type": "string", "description": "https webhook for job completion"},
        "job_id": {"type": "string"},
        "op": {"type": "string", "enum": ["status", "result", "cancel"]},
        "max_tokens": {"type": "integer", "description": "cap on result size"},
    },
    "required": ["action"],
}


def build_mcp(container_factory: Any = get_container) -> MCPServer:
    # subscriptions=False: no `subscriptions/listen` stream. The gateway exposes one fixed tool and never emits
    # list-changed events, and in Lambda a listen request would be held open until the function times out.
    srv = MCPServer("mcp-gateway", version=__version__,
                    instructions="Use tool_gateway to search, describe and execute any available tool.",
                    subscriptions=False)

    @srv.tool(name=TOOL_NAME, description=TOOL_DESCRIPTION,
              annotations=types.ToolAnnotations(title="Tool gateway", open_world_hint=True))
    async def tool_gateway(  # noqa: PLR0913 - mirrors TOOL_SCHEMA
        action: Literal["search", "describe", "execute", "job"],
        query: str | None = None,
        top_k: int | None = None,
        include_schema: bool = False,
        tools: list[str] | None = None,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        mode: Literal["auto", "sync", "async"] = "auto",
        confirm: bool = False,
        idempotency_key: str | None = None,
        callback_url: str | None = None,
        job_id: str | None = None,
        op: Literal["status", "result", "cancel"] | None = None,
        max_tokens: int | None = None,
    ) -> types.CallToolResult:
        c: Container = container_factory()
        principal = current_principal.get()
        if principal is None:
            raise AuthError("not authenticated")
        if not c.gateway.gateway_def_tokens:
            c.gateway.gateway_def_tokens = c.counter.count_tool(
                {"name": TOOL_NAME, "description": TOOL_DESCRIPTION, "input_schema": TOOL_SCHEMA})
        req = {"action": action, "query": query, "top_k": top_k, "include_schema": include_schema, "tools": tools,
               "tool": tool, "arguments": arguments, "mode": mode, "confirm": confirm,
               "idempotency_key": idempotency_key, "callback_url": callback_url, "job_id": job_id, "op": op,
               "max_tokens": max_tokens}
        payload, is_error = await c.gateway.handle(principal, req)
        text = json.dumps(payload, separators=(",", ":"), default=str)
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=is_error)

    # Swap the verbose generated schema for the compact one (argument validation still uses the signature).
    registered = srv._tool_manager.get_tool(TOOL_NAME)  # noqa: SLF001
    if registered is not None:
        registered.parameters = TOOL_SCHEMA

    @srv.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "version": __version__})

    @srv.custom_route("/v1/savings", methods=["GET"])
    async def savings(request: Request) -> JSONResponse:
        c: Container = container_factory()
        p = current_principal.get()
        days = max(1, min(90, int(request.query_params.get("days", "7"))))
        tenant = request.query_params.get("tenant") if p and c.policy.is_admin(p) else (p.tenant if p else None)
        report = c.meter.report(tenant if tenant != "*" else None, days)
        visible, baseline = c.gateway.visible(p) if p else (set(), 0)
        report["catalog"] = {"tools_visible": len(visible), "tokens_if_all_exposed_directly": baseline,
                             "gateway_tool_tokens": c.gateway.gateway_def_tokens or c.counter.count_tool(
                                 tool_definition(TOOL_NAME, TOOL_DESCRIPTION, TOOL_SCHEMA))}
        return JSONResponse(report)

    @srv.custom_route("/v1/admin/sync", methods=["POST"])
    async def admin_sync(request: Request) -> JSONResponse:
        from mcp_gateway.registry.sync import sync_registry

        c: Container = container_factory()
        p = current_principal.get()
        try:
            if p is None:
                raise AuthError("not authenticated")
            c.policy.require_admin(p)
        except GatewayError as e:
            return JSONResponse({"ok": False, "error": e.info().model_dump()}, status_code=403)
        only = request.query_params.get("servers")
        report = await sync_registry(c.config, c.store, c.upstreams, c.index, c.counter,
                                     only.split(",") if only else None)
        c.gateway._tools_cache = (0.0, {})  # noqa: SLF001 - force refresh
        audit("admin.sync", p, "ok", tools=report.total_tools)
        return JSONResponse(report.model_dump())

    @srv.custom_route("/v1/jobs/{job_id}", methods=["GET"])
    async def job_status(request: Request) -> JSONResponse:
        c: Container = container_factory()
        p = current_principal.get()
        try:
            if p is None:
                raise AuthError("not authenticated")
            job = c.jobs.get(p, request.path_params["job_id"])
        except GatewayError as e:
            return JSONResponse({"ok": False, "error": e.info().model_dump()}, status_code=404)
        return JSONResponse({"ok": True, "job": job.public()})

    return srv


class AuthMiddleware:
    """Authenticates every HTTP request except /health and stores the Principal in a contextvar."""

    PUBLIC = {"/health"}

    def __init__(self, app: Any, container_factory: Any = get_container) -> None:
        self.app = app
        self.container_factory = container_factory

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("path") in self.PUBLIC:
            await self.app(scope, receive, send)
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        authorizer = None
        event = scope.get("aws.event")
        if isinstance(event, dict):
            authorizer = (event.get("requestContext", {}).get("authorizer") or {}).get("lambda")
        try:
            principal = self.container_factory().auth.authenticate(headers, authorizer)
        except GatewayError as e:
            log_event(log, "auth failed", path=scope.get("path"), reason=e.message)
            resp = JSONResponse({"error": {"code": e.code, "message": e.message}}, status_code=401,
                                headers={"WWW-Authenticate": 'Bearer realm="mcp-gateway"'})
            await resp(scope, receive, send)
            return
        token = current_principal.set(principal)
        try:
            await self.app(scope, receive, send)
        finally:
            current_principal.reset(token)


def build_app(container_factory: Any = get_container, allowed_hosts: list[str] | None = None) -> Any:
    srv = build_mcp(container_factory)
    security = TransportSecuritySettings(enable_dns_rebinding_protection=bool(allowed_hosts),
                                         allowed_hosts=allowed_hosts or [], allowed_origins=[])
    inner = srv.streamable_http_app(stateless_http=True, json_response=True, transport_security=security)
    return AuthMiddleware(inner, container_factory)
