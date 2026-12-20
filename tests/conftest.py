from __future__ import annotations

import os

import pytest

os.environ.setdefault("MGW_API_KEY_PEPPER", "test-pepper-0123456789abcdef")

from mcp_gateway.config import Settings, load_gateway_config  # noqa: E402
from mcp_gateway.container import Container, build_container  # noqa: E402
from mcp_gateway.models import Principal  # noqa: E402
from mcp_gateway.registry.sync import sync_registry  # noqa: E402
from mcp_gateway.storage.memory import LocalBlobStore, MemoryStore  # noqa: E402


def make_settings(**kw) -> Settings:
    base = dict(backend="local", auth_mode="api_key", config_path="config/gateway.yaml", sync_timeout_s=5.0,
                heartbeat_s=0.2, stale_heartbeat_s=1.0, index_refresh_s=0, embedder="hashing", log_level="WARNING")
    base.update(kw)
    return Settings(**base)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
async def container(tmp_path, settings) -> Container:
    c = build_container(settings, load_gateway_config("config/gateway.yaml"), MemoryStore(),
                        LocalBlobStore(tmp_path / "blobs"))
    await sync_registry(c.config, c.store, c.upstreams, c.index, c.counter)
    c.gateway.gateway_def_tokens = 320
    return c


@pytest.fixture
def engineer() -> Principal:
    return Principal(subject="eng-1", tenant="default", roles=["engineer"])


@pytest.fixture
def viewer() -> Principal:
    return Principal(subject="viewer-1", tenant="default", roles=["default"])
