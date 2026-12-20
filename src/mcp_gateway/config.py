"""Runtime settings (environment) and the gateway YAML config (upstreams, policies, pricing)."""

from __future__ import annotations

import os
import re
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")


class Settings(BaseSettings):
    """Process settings. Every field can be set with an MGW_<NAME> environment variable."""

    model_config = SettingsConfigDict(env_prefix="MGW_", env_file=".env", extra="ignore")

    env: str = "local"
    backend: Literal["local", "aws"] = "local"
    config_path: str = "config/gateway.yaml"
    log_level: str = "INFO"

    # AWS resources (backend=aws)
    aws_region: str = Field(default_factory=lambda: os.environ.get("AWS_REGION", "us-east-1"))
    table_name: str = "mcp-gateway"
    bucket: str = ""
    job_queue_url: str = ""
    events_topic_arn: str = ""
    ecs_cluster: str = ""
    ecs_task_definition: str = ""
    ecs_container_name: str = "job-runner"
    ecs_subnets: str = ""  # comma separated
    ecs_security_groups: str = ""  # comma separated
    ssm_prefix: str = "/mcp-gateway"
    dynamodb_endpoint: str = ""  # local dev: DynamoDB Local (persistent) instead of the in-memory store

    # Local development conveniences
    sync_on_start: bool = True  # backend=local: discover upstream tools when the server starts
    dev_api_key: str = ""  # backend=local: register this mgw_<id>_<secret> key (admin) at startup

    # Search
    embedder: Literal["hashing", "bedrock", "fastembed"] = "hashing"
    embed_dim: int = 512
    bedrock_embed_model: str = "amazon.titan-embed-text-v2:0"
    vector_store: Literal["memory", "qdrant"] = "memory"
    qdrant_url: str = ""
    qdrant_api_key_ref: str = ""
    qdrant_collection: str = "mcp_tools"
    search_top_k: int = 5
    search_max_top_k: int = 10
    min_search_score: float = 0.0
    index_refresh_s: int = 60

    # Execution
    sync_timeout_s: float = 25.0
    lambda_job_max_s: float = 600.0
    default_max_runtime_s: float = 3600.0
    hard_max_runtime_s: float = 4 * 3600.0
    heartbeat_s: float = 30.0
    stale_heartbeat_s: float = 180.0
    response_token_budget: int = 2000
    result_retention_days: int = 7

    # Tokens and cost
    token_counter: Literal["estimate", "anthropic"] = "estimate"  # noqa: S105 - not a secret
    token_count_model: str = "claude-opus-5-5"  # noqa: S105 - not a secret

    # Auth
    auth_mode: Literal["api_key", "jwt", "both", "disabled"] = "api_key"
    api_key_pepper_ref: str = "env:MGW_API_KEY_PEPPER"
    trust_apigw_authorizer: bool = False
    jwt_issuer: str = ""
    jwt_audience: str = ""
    jwt_tenant_claim: str = "custom:tenant"
    jwt_roles_claim: str = "cognito:groups"

    # Observability
    emf_enabled: bool = False

    @property
    def subnets(self) -> list[str]:
        return [s for s in self.ecs_subnets.split(",") if s]

    @property
    def security_groups(self) -> list[str]:
        return [s for s in self.ecs_security_groups.split(",") if s]


class TransportKind(StrEnum):
    stdio = "stdio"
    http = "http"
    sse = "sse"
    inprocess = "inprocess"  # tests and demos: an importable MCPServer object


class ToolOverride(BaseModel):
    expected_duration_s: float | None = None
    max_runtime_s: float | None = None
    tags: list[str] = Field(default_factory=list)
    disabled: bool = False
    idempotent: bool | None = None


class UpstreamServerConfig(BaseModel):
    name: str
    transport: TransportKind
    url: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)  # values may be "ssm:/path" or "env:VAR"
    target: str | None = None  # "module:attr" for inprocess
    protocol: str = "auto"  # auto | legacy | a pinned modern version
    timeout_s: float = 25.0
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)
    description: str = ""
    tools: dict[str, ToolOverride] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError("server name must match ^[a-z][a-z0-9_-]{0,39}$")
        return v

    @model_validator(mode="after")
    def _check_transport(self) -> UpstreamServerConfig:
        if self.transport in (TransportKind.http, TransportKind.sse) and not self.url:
            raise ValueError(f"{self.name}: url is required for {self.transport} transport")
        if self.transport is TransportKind.stdio and not self.command:
            raise ValueError(f"{self.name}: command is required for stdio transport")
        if self.transport is TransportKind.inprocess and not self.target:
            raise ValueError(f"{self.name}: target is required for inprocess transport")
        return self


class RolePolicy(BaseModel):
    allow: list[str] = Field(default_factory=lambda: ["*"])
    deny: list[str] = Field(default_factory=list)
    allow_destructive: bool = False
    admin: bool = False


class TenantPolicy(BaseModel):
    rate_limit_per_min: int = 600
    webhook_domains: list[str] = Field(default_factory=list)
    allow: list[str] = Field(default_factory=lambda: ["*"])
    deny: list[str] = Field(default_factory=list)


class ModelPrice(BaseModel):
    input_per_mtok: float
    output_per_mtok: float
    cache_read_multiplier: float = 0.1


class SecurityConfig(BaseModel):
    pin_schemas: bool = True  # quarantine tools whose description/schema changed after first approval
    quarantine_suspicious: bool = True
    max_description_chars: int = 1200
    require_confirm_for_destructive: bool = True
    allow_http_webhooks: bool = False  # only for local development


class GatewayConfig(BaseModel):
    upstreams: list[UpstreamServerConfig] = Field(default_factory=list)
    roles: dict[str, RolePolicy] = Field(default_factory=lambda: {"default": RolePolicy()})
    tenants: dict[str, TenantPolicy] = Field(default_factory=lambda: {"default": TenantPolicy()})
    pricing: dict[str, ModelPrice] = Field(
        default_factory=lambda: {
            "claude-opus-5-5": ModelPrice(input_per_mtok=4.0, output_per_mtok=20.0),
            "claude-sonnet-5-5": ModelPrice(input_per_mtok=2.0, output_per_mtok=10.0),
            "claude-haiku-5-5": ModelPrice(input_per_mtok=0.10, output_per_mtok=0.50),
        }
    )
    pricing_model: str = "claude-opus-5-5"
    security: SecurityConfig = Field(default_factory=SecurityConfig)

    @model_validator(mode="after")
    def _unique_servers(self) -> GatewayConfig:
        names = [u.name for u in self.upstreams]
        dupes = {n for n in names if names.count(n) > 1}
        if dupes:
            raise ValueError(f"duplicate upstream names: {sorted(dupes)}")
        if self.pricing_model not in self.pricing:
            raise ValueError(f"pricing_model {self.pricing_model!r} missing from pricing table")
        return self

    def upstream(self, name: str) -> UpstreamServerConfig | None:
        return next((u for u in self.upstreams if u.name == name), None)

    def tenant(self, name: str) -> TenantPolicy:
        return self.tenants.get(name) or self.tenants.get("default") or TenantPolicy()


def load_gateway_config(path: str | Path) -> GatewayConfig:
    p = Path(path)
    if not p.exists():
        return GatewayConfig()
    data: dict[str, Any] = yaml.safe_load(p.read_text()) or {}
    return GatewayConfig.model_validate(data)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
