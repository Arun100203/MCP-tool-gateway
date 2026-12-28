"""A fake upstream MCP server that knows people by their token, and a fake OAuth provider for it.

Also runs by hand, to try /connect in a browser:  .venv/bin/python -m tests.fake_company 8098
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import secrets
import sys
import time
from typing import Any
from urllib.parse import urlencode

import mcp_types as types
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Mount, Route

_me: contextvars.ContextVar[str] = contextvars.ContextVar("me", default="?")


class FakeCompany:
    def __init__(self) -> None:
        self.people = {"Bearer service-token": "service", "Bearer alice-token": "alice", "Bearer bob-token": "bob"}
        self.seen: list[dict[str, str]] = []  # headers of every MCP request
        self.codes: dict[str, dict[str, str]] = {}
        self.refresh: dict[str, str] = {}
        self.next_person = "alice"  # who is "logged in" at the provider
        self.expires_in = 3600
        self.token_calls = 0
        self.refresh_calls = 0
        self.app = self._build()

    def issue(self, person: str) -> dict[str, Any]:
        access, refresh = "at-" + secrets.token_hex(12), "rt-" + secrets.token_hex(12)
        self.people[f"Bearer {access}"] = person
        self.refresh[refresh] = person
        return {"access_token": access, "refresh_token": refresh, "expires_in": self.expires_in,
                "token_type": "Bearer"}

    def revoke_access_tokens(self) -> None:
        self.people = {k: v for k, v in self.people.items() if not k.startswith("Bearer at-")}

    def _build(self) -> Any:
        srv = MCPServer("company")

        @srv.tool(annotations=types.ToolAnnotations(read_only_hint=True))
        def whoami() -> dict:
            """Show whose account is used."""
            return {"me": _me.get()}

        @srv.tool(annotations=types.ToolAnnotations(read_only_hint=True))
        def slow_report(seconds: float = 0.2) -> dict:
            """Build a private report."""
            time.sleep(min(seconds, 2))
            return {"private_report_of": _me.get()}

        inner = srv.streamable_http_app(stateless_http=True, json_response=True, transport_security=(
            TransportSecuritySettings(enable_dns_rebinding_protection=False)))

        async def guarded(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] != "http":
                return await inner(scope, receive, send)
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            self.seen.append(headers)
            person = self.people.get(headers.get("authorization", ""))
            if person is None:
                return await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
            reset = _me.set(person)
            try:
                await inner(scope, receive, send)
            finally:
                _me.reset(reset)

        async def authorize(r: Request) -> RedirectResponse:
            q = r.query_params
            code = secrets.token_hex(8)
            self.codes[code] = {"challenge": q["code_challenge"], "redirect": q["redirect_uri"],
                                "person": self.next_person}
            return RedirectResponse(f"{q['redirect_uri']}?{urlencode({'code': code, 'state': q['state']})}")

        async def token(r: Request) -> JSONResponse:
            self.token_calls += 1
            f = await r.form()
            if f.get("client_id") != "client-1" or f.get("client_secret") != "client-secret-value":
                return JSONResponse({"error": "invalid_client"}, status_code=401)
            if f["grant_type"] == "refresh_token":
                self.refresh_calls += 1
                person = self.refresh.pop(str(f["refresh_token"]), None)  # each refresh token works once
                return JSONResponse(self.issue(person)) if person else JSONResponse({"error": "invalid_grant"}, 400)
            rec = self.codes.pop(str(f["code"]), None)
            digest = base64.urlsafe_b64encode(hashlib.sha256(str(f["code_verifier"]).encode()).digest())
            if not rec or rec["challenge"] != digest.rstrip(b"=").decode() or rec["redirect"] != f["redirect_uri"]:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            return JSONResponse(self.issue(rec["person"]))

        return Starlette(routes=[Route("/authorize", authorize), Route("/token", token, methods=["POST"]),
                                 Mount("/", app=guarded)], lifespan=lambda _: inner.router.lifespan_context(inner))


if __name__ == "__main__":
    uvicorn.run(FakeCompany().app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
