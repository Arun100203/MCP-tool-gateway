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

from mcp_gateway.config import GatewayConfig, TransportKind, UpstreamServerConfig
from mcp_gateway.errors import CircuitOpenError, NotFoundError, UpstreamError, UpstreamTimeoutError
from mcp_gateway.logging import get_logger, log_event
from mcp_gateway.secrets import SecretResolver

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
    def __init__(self, config: GatewayConfig, secrets: SecretResolver | None = None) -> None:
        self.config = config
        self.secrets = secrets or SecretResolver()
        self._breakers: dict[str, _Breaker] = {}

    def server(self, name: str) -> UpstreamServerConfig:
        cfg = self.config.upstream(name)
        if cfg is None or not cfg.enabled:
            raise NotFoundError(f"unknown or disabled upstream server '{name}'")
        return cfg

    def _breaker(self, name: str) -> _Breaker:
        return self._breakers.setdefault(name, _Breaker())

    def _target(self, cfg: UpstreamServerConfig, timeout_s: float, http: httpx2.AsyncClient | None) -> Any:
        if cfg.transport is TransportKind.http:
            return streamable_http_client(cfg.url or "", http_client=http)
        if cfg.transport is TransportKind.sse:
            return sse_client(cfg.url or "", headers=self.secrets.resolve_map(cfg.headers), timeout=10.0,
                              sse_read_timeout=timeout_s + 5)
        if cfg.transport is TransportKind.stdio:
            env = {k: os.environ[k] for k in _SAFE_ENV if k in os.environ}
            env.update(self.secrets.resolve_map(cfg.env))
            return StdioServerParameters(command=cfg.command or "", args=cfg.args, env=env)
        module, _, attr = (cfg.target or "").partition(":")
        return getattr(importlib.import_module(module), attr)

    @asynccontextmanager
    async def connect(self, name: str, timeout_s: float | None = None) -> AsyncIterator[Client]:
        cfg = self.server(name)
        t = timeout_s or cfg.timeout_s
        async with AsyncExitStack() as stack:
            http = None
            if cfg.transport is TransportKind.http:
                # The SDK does not close a client it was given, so this context owns its lifetime.
                http = await stack.enter_async_context(httpx2.AsyncClient(
                    headers=self.secrets.resolve_map(cfg.headers), timeout=httpx2.Timeout(t + 5, connect=10.0)))
            client = await stack.enter_async_context(
                Client(self._target(cfg, t, http), mode=cfg.protocol, read_timeout_seconds=t))  # type: ignore[arg-type]
            yield client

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
                        ) -> types.CallToolResult:
        """Call one upstream tool. Connection-level failures are retried only when the tool is read-only or
        idempotent; a tool-level error (is_error=True) is returned to the caller, never retried."""
        breaker = self._breaker(server)
        breaker.check(server)
        attempts = 2 if retry_safe else 1
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                with anyio.fail_after(timeout_s):
                    async with self.connect(server, timeout_s=timeout_s) as client:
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
                last = e
                log_event(log, "call_tool failed", server=server, tool=tool, attempt=attempt, error=repr(e)[:300])
                if attempt + 1 < attempts:
                    await anyio.sleep(0.3)
        breaker.failure()
        raise UpstreamError(f"upstream '{server}' failed: {type(last).__name__}: {last}"[:500])
