"""Local development server: same app as Lambda, served by uvicorn, with in-process job workers."""

from __future__ import annotations

import asyncio

import uvicorn

from mcp_gateway.container import get_container
from mcp_gateway.logging import get_logger, log_event

log = get_logger(__name__)


def bootstrap() -> None:
    c = get_container()
    s = c.settings
    if s.backend != "local":
        return
    if s.dev_api_key and c.auth.api_keys:
        c.auth.api_keys.register_raw(s.dev_api_key, tenant="default", subject="developer", roles=["default", "admin"])
        log_event(log, "dev API key registered (admin)")
    if s.sync_on_start and c.config.upstreams:
        from mcp_gateway.registry.sync import sync_registry

        report = asyncio.run(sync_registry(c.config, c.store, c.upstreams, c.index, c.counter))
        log_event(log, "startup sync", tools=report.total_tools, servers=report.servers)


def serve(host: str = "127.0.0.1", port: int = 8080) -> None:
    from mcp_gateway.server import build_app

    bootstrap()
    uvicorn.run(build_app(), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    serve()
