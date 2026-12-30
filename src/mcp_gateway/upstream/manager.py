"""Connections to upstream MCP servers (Streamable HTTP, SSE, stdio, in-process) with timeouts, retries and a
per-server circuit breaker.

Lambda containers are short-lived and stateless, so a connection is opened per operation. The protocol
negotiation cost (~100-400 ms) is paid only on `execute` and on registry sync, never on `search`/`describe`.
"""

from __future__ import annotations

import importlib
import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

import anyio
import httpx2
import mcp_types as types
from mcp import Client
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

from mcp_gateway.auth.connections import User, UserConnections
from mcp_gateway.config import GatewayConfig, TransportKind, UpstreamServerConfig, https_or_local, is_reference
from mcp_gateway.errors import (
    CircuitOpenError,
    ConnectRequiredError,
    ForbiddenError,
    NotFoundError,
    UpstreamError,
    UpstreamTimeoutError,
)
from mcp_gateway.logging import get_logger, log_event
from mcp_gateway.secrets import SecretResolver
from mcp_gateway.upstream.aws_auth import RoleSessions, SigV4, session_name

log = get_logger(__name__)
_SAFE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "PYTHONPATH", "VIRTUAL_ENV", "NODE_PATH", "TMPDIR")


@dataclass
class _Breaker:
    failures: int = 0
    opened_at: float = 0.0
    threshold: int = 5
    cooldown_s: float = 30.0

    def check(self, server: str) -> None:
        if self.failures >= self.threshold and time.time() - self.opened_at < self.cooldown_s:
            raise CircuitOpenError(f"upstream '{server}' is temporarily unavailable (circuit open)")

    def success(self) -> None:
        self.failures = 0

    def failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = time.time()


class UpstreamManager:
    def __init__(self, config: GatewayConfig, secrets: SecretResolver | None = None,
                 connections: UserConnections | None = None) -> None:
        self.config = config
        self.secrets = secrets or SecretResolver()
        self.connections = connections
        self._breakers: dict[str, _Breaker] = {}
        self._aws = RoleSessions()

    def server(self, name: str) -> UpstreamServerConfig:
        cfg = self.config.upstream(name)
        if cfg is None or not cfg.enabled:
            raise NotFoundError(f"unknown or disabled upstream server '{name}'")
        return cfg

    def _breaker(self, name: str) -> _Breaker:
        return self._breakers.setdefault(name, _Breaker())

    def _url(self, cfg: UpstreamServerConfig) -> str:
        if not is_reference(cfg.url):
            return cfg.url or ""
        url = self.secrets.resolve(cfg.url)
        if not https_or_local(url):  # never repeat the address: it was kept out of the configuration on purpose
            raise UpstreamError(f"the address of '{cfg.name}' is missing or does not use https", retryable=False)
        return url

    def _target(self, cfg: UpstreamServerConfig, timeout_s: float, http: httpx2.AsyncClient | None) -> Any:
        if cfg.transport is TransportKind.http:
            return streamable_http_client(self._url(cfg), http_client=http)
        if cfg.transport is TransportKind.sse:
            return sse_client(self._url(cfg), headers=self.secrets.resolve_map(cfg.headers), timeout=10.0,
                              sse_read_timeout=timeout_s + 5)
        if cfg.transport is TransportKind.stdio:
            env = {k: os.environ[k] for k in _SAFE_ENV if k in os.environ}
            env.update(self.secrets.resolve_map(cfg.env))
            return StdioServerParameters(command=cfg.command or "", args=cfg.args, env=env)
        module, _, attr = (cfg.target or "").partition(":")
        return getattr(importlib.import_module(module), attr)

    @asynccontextmanager
    async def connect(self, name: str, timeout_s: float | None = None, personal: dict[str, str] | None = None,
                      rejected: list[int] | None = None, user: User | None = None) -> AsyncIterator[Client]:
        """`personal`: the caller's own credential header, which replaces any shared one. `rejected` collects 401s."""
        cfg = self.server(name)
        t = timeout_s or cfg.timeout_s
        async with AsyncExitStack() as stack:
            http = None
            if cfg.transport is TransportKind.http:
                # The SDK does not close a client it was given, so this context owns its lifetime.
                async def on_response(resp: httpx2.Response) -> None:
                    if resp.status_code == 401 and rejected is not None:
                        rejected.append(401)

                headers = self._headers(cfg, personal)
                signer = SigV4(self._aws, cfg.aws_auth, self.secrets.resolve(cfg.aws_auth.role), session_name(user)) \
                    if cfg.aws_auth else None
                http = await stack.enter_async_context(httpx2.AsyncClient(
                    headers=headers, auth=signer, event_hooks={"response": [on_response]},
                    timeout=httpx2.Timeout(t + 5, connect=10.0)))
            client = await stack.enter_async_context(
                Client(self._target(cfg, t, http), mode=cfg.protocol, read_timeout_seconds=t))  # type: ignore[arg-type]
            yield client

    def _headers(self, cfg: UpstreamServerConfig, personal: dict[str, str] | None) -> dict[str, str]:
        if personal is None:
            return self.secrets.resolve_map(cfg.headers)
        # A personal call never carries a shared secret: only plain settings such as a toolset header are kept.
        own = {k.lower() for k in personal} | {"authorization", "cookie"}
        plain = {k: v for k, v in cfg.headers.items() if k.lower() not in own and not v.startswith(("ssm:", "env:"))}
        return {**plain, **personal}

    async def probe(self, name: str, personal: dict[str, str]) -> bool:
        """False when the server rejects this credential. Other failures say nothing about it, so they are raised."""
        rejected: list[int] = []
        try:
            with anyio.fail_after(15):
                async with self.connect(name, timeout_s=10, personal=personal, rejected=rejected) as client:
                    await client.list_tools(cache_mode="bypass")
        except Exception as e:  # noqa: BLE001
            if rejected:
                return False
            raise UpstreamError(f"could not reach '{name}' to check the token: {type(e).__name__}") from None
        return not rejected

    async def list_tools(self, name: str) -> list[types.Tool]:
        breaker = self._breaker(name)
        breaker.check(name)
        last: Exception | None = None
        for attempt in range(3):
            try:
                with anyio.fail_after(self.server(name).timeout_s + 10):
                    async with self.connect(name) as client:
                        tools: list[types.Tool] = []
                        cursor: str | None = None
                        while True:
                            page = await client.list_tools(cursor=cursor, cache_mode="bypass")
                            tools.extend(page.tools)
                            cursor = page.next_cursor
                            if not cursor:
                                break
                breaker.success()
                return tools
            except NotFoundError:
                raise
            except Exception as e:  # noqa: BLE001 - network / protocol errors are retried
                last = e
                log_event(log, "list_tools failed", server=name, attempt=attempt, error=repr(e)[:300])
                await anyio.sleep(0.5 * 2**attempt)
        breaker.failure()
        raise UpstreamError(f"could not list tools from '{name}': {last!r}"[:500])

    async def call_tool(self, server: str, tool: str, arguments: dict[str, Any], timeout_s: float,
                        retry_safe: bool = False,
                        progress: Callable[[float, float | None, str | None], Any] | None = None,
                        user: User | None = None) -> types.CallToolResult:
        """Call one upstream tool. Connection-level failures are retried only when the tool is read-only or
        idempotent; a tool-level error (is_error=True) is returned to the caller, never retried.

        For a server with `user_auth` the call runs as `user`, with that person's own credential or not at all."""
        cfg = self.server(server)
        token: str | None = None
        if cfg.user_auth:
            if user is None or self.connections is None:
                raise ForbiddenError(f"'{server}' needs the caller's own account")
            token = await self.connections.token(server, user)
        breaker = self._breaker(server)
        breaker.check(server)
        attempts = 2 if retry_safe else 1
        last: Exception | None = None
        attempt, renewed = 0, False
        while attempt < attempts:
            personal = self.connections.header(cfg.user_auth, token) if cfg.user_auth and self.connections and token \
                else None
            rejected: list[int] = []
            try:
                with anyio.fail_after(timeout_s):
                    async with self.connect(server, timeout_s=timeout_s, personal=personal,
                                            rejected=rejected, user=user) as client:
                        result = await client.call_tool(tool, arguments, read_timeout_seconds=timeout_s,
                                                        progress_callback=progress)
                breaker.success()
                return result
            except TimeoutError as e:
                breaker.failure()
                raise UpstreamTimeoutError(f"'{server}.{tool}' did not finish within {timeout_s:.0f}s") from e
            except NotFoundError:
                raise
            except Exception as e:  # noqa: BLE001
                if rejected and token and user and self.connections:
                    # One person's bad token: not a server failure, so it must not open the circuit for everybody.
                    if renewed:
                        raise ConnectRequiredError(
                            f"'{server}' rejected your account. Ask the user to reconnect it at "
                            f"{self.connections.public_url}/connect, then retry.") from None
                    renewed = True  # a 401 means the call was refused, so repeating it is safe
                    token = await self.connections.token(server, user, rejected=token)
                    continue
                last = e
                log_event(log, "call_tool failed", server=server, tool=tool, attempt=attempt, error=repr(e)[:300])
                attempt += 1
                if attempt < attempts:
                    await anyio.sleep(0.3)
        breaker.failure()
        raise UpstreamError(f"upstream '{server}' failed: {type(last).__name__}: {last}"[:500])
