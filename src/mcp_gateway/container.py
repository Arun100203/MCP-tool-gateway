"""Dependency wiring. One Container per process (Lambda container, Fargate task or local server)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache

from mcp_gateway.auth import Authenticator, Policy, RateLimiter
from mcp_gateway.auth.connections import UserConnections
from mcp_gateway.config import GatewayConfig, Settings, get_settings, load_gateway_config
from mcp_gateway.gateway import GatewayService
from mcp_gateway.jobs.backends import (
    FargateLauncher,
    LocalDispatcher,
    LocalNotifier,
    SnsNotifier,
    SqsDispatcher,
)
from mcp_gateway.jobs.service import JobService
from mcp_gateway.jobs.webhook import deliver
from mcp_gateway.logging import configure_logging
from mcp_gateway.metrics.savings import SavingsMeter
from mcp_gateway.metrics.tokens import TokenCounter, build_token_counter
from mcp_gateway.models import JobEvent
from mcp_gateway.search.embeddings import build_embedder
from mcp_gateway.search.retriever import IndexManager, QdrantMirror
from mcp_gateway.secrets import SecretResolver
from mcp_gateway.storage.base import BlobStore, Store
from mcp_gateway.storage.memory import LocalBlobStore, MemoryStore
from mcp_gateway.upstream.manager import UpstreamManager


@dataclass
class Container:
    settings: Settings
    config: GatewayConfig
    secrets: SecretResolver
    store: Store
    blobs: BlobStore
    counter: TokenCounter
    index: IndexManager
    upstreams: UpstreamManager
    jobs: JobService
    meter: SavingsMeter
    policy: Policy
    auth: Authenticator
    gateway: GatewayService
    connections: UserConnections


def webhook_secret(settings: Settings, secrets: SecretResolver, tenant: str) -> str:
    if settings.backend == "aws":
        return secrets.resolve(f"ssm:{settings.ssm_prefix}/webhook-secrets/{tenant}")
    return os.environ.get("MGW_WEBHOOK_SECRET", "dev-webhook-secret-change-me")


def build_container(settings: Settings | None = None, config: GatewayConfig | None = None,
                    store: Store | None = None, blobs: BlobStore | None = None) -> Container:
    s = settings or get_settings()
    configure_logging(s.log_level)
    cfg = config or load_gateway_config(s.config_path)
    secrets = SecretResolver(s.aws_region)
    if s.backend == "aws" and cfg.security.allow_http_webhooks:
        raise ValueError("security.allow_http_webhooks must be false in AWS: it turns off webhook SSRF checks")

    if s.backend == "aws":
        from mcp_gateway.storage.aws import DynamoStore, S3BlobStore

        store = store or DynamoStore(s.table_name, s.aws_region)
        blobs = blobs or S3BlobStore(s.bucket, s.aws_region)
        dispatcher = SqsDispatcher(s.job_queue_url, s.aws_region)
        notifier = SnsNotifier(s.events_topic_arn, s.aws_region)
        launcher = (FargateLauncher(s.ecs_cluster, s.ecs_task_definition, s.ecs_container_name, s.subnets,
                                    s.security_groups, s.aws_region) if s.ecs_cluster and s.ecs_task_definition
                    else None)
        runner_kind = "lambda"
    else:
        if store is None and s.dynamodb_endpoint:
            from mcp_gateway.storage.aws import DynamoStore

            store = DynamoStore(s.table_name, s.aws_region, endpoint_url=s.dynamodb_endpoint)
            store.ensure_table()
        store = store or MemoryStore()
        blobs = blobs or LocalBlobStore(os.environ.get("MGW_DATA_DIR", ".data") + "/blobs")
        dispatcher = LocalDispatcher()

        def local_deliver(event: JobEvent) -> None:
            deliver(event.callback_url or "", event.model_dump(mode="json", exclude={"callback_url", "result_key"}),
                    webhook_secret(s, secrets, event.tenant),
                    allowed_domains=cfg.tenant(event.tenant).webhook_domains,
                    allow_http=cfg.security.allow_http_webhooks)

        notifier = LocalNotifier(local_deliver)
        launcher = None
        runner_kind = "local"

    counter = build_token_counter(s.token_counter, s.token_count_model)
    embedder = build_embedder(s.embedder, dim=s.embed_dim, region=s.aws_region, bedrock_model=s.bedrock_embed_model)
    qdrant = None
    if s.vector_store == "qdrant" and s.qdrant_url:
        try:
            qdrant = QdrantMirror(s.qdrant_url, secrets.resolve(s.qdrant_api_key_ref) or None, s.qdrant_collection,
                                  embedder.dim)
        except Exception:  # noqa: BLE001 - optional; in-memory search is the fallback
            qdrant = None
    index = IndexManager(embedder, blobs, store, refresh_s=s.index_refresh_s, qdrant=qdrant)
    connections = UserConnections(cfg, store, secrets, s.user_token_key_ref, s.public_url or "http://127.0.0.1:8080")
    upstreams = UpstreamManager(cfg, secrets, connections)
    connections.probe = upstreams.probe
    jobs = JobService(s, cfg, store, blobs, dispatcher, notifier, upstreams, counter, launcher, runner_kind)
    if isinstance(dispatcher, LocalDispatcher):
        dispatcher.handler = jobs.process
    meter = SavingsMeter(store, cfg, env=s.env, emf=s.emf_enabled)
    policy = Policy(cfg)
    auth = Authenticator(s, store, secrets)
    gateway = GatewayService(s, cfg, store, index, upstreams, jobs, counter, meter, policy, RateLimiter(store, cfg))
    return Container(s, cfg, secrets, store, blobs, counter, index, upstreams, jobs, meter, policy, auth, gateway,
                     connections)


@lru_cache(maxsize=1)
def get_container() -> Container:
    return build_container()
