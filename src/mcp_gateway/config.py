"""Runtime settings (environment) and the gateway YAML config (upstreams, policies, pricing)."""

from __future__ import annotations

import os
import re
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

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
    max_active_jobs: int = 5  # per person
    heartbeat_s: float = 30.0
    stale_heartbeat_s: float = 180.0
    response_token_budget: int = 2000

    # action=code: a sandboxed script that calls read-only tools and returns only what it prints
    code_enabled: bool = True
    code_timeout_s: float = 20.0  # must end before the API Lambda (29 s) and API Gateway (30 s) do
    code_max_calls: int = 20
    code_max_steps: int = 200_000
    result_retention_days: int = 7

    # Tokens and cost
    token_counter: Literal["estimate", "anthropic"] = "estimate"  # noqa: S105 - not a secret
    token_count_model: str = "claude-opus-5-5"  # noqa: S105 - not a secret

    # Auth
    auth_mode: Literal["api_key", "jwt", "both", "disabled"] = "api_key"
    api_key_pepper_ref: str = "env:MGW_API_KEY_PEPPER"
    trust_apigw_authorizer: bool = False
    # Personal connections (upstreams with user_auth)
    user_token_key_ref: str = "env:MGW_USER_TOKEN_KEY"  # noqa: S105 - a reference; encrypts tokens at rest
    public_url: str = ""  # where browsers reach this gateway; OAuth redirects go to <public_url>/oauth/callback
    # Login (Cognito or another OIDC provider), used when auth_mode is jwt or both
    jwt_issuer: str = ""
    jwt_audience: str = ""  # accepted client ids, comma-separated; required with jwt_issuer
    login_url: str = ""  # Cognito domain; adds "Sign in" to /connect
    login_web_client_id: str = ""  # public client of the /connect page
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
    search_hints: str = Field(default="", max_length=400)  # words people use for this tool; only search sees them


def is_reference(value: str | None) -> bool:
    return (value or "").startswith(("ssm:", "env:"))


def https_or_local(url: str) -> bool:
    p = urlparse(url)
    local = p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1")
    return bool(p.hostname) and (p.scheme == "https" or local)


class OAuthConfig(BaseModel):
    """An OAuth 2.0 client you registered with the provider. Redirect URI: <public_url>/oauth/callback."""

    authorize_url: str
    token_url: str
    client_id: str  # literal, "ssm:/path" or "env:VAR"
    client_secret: str = ""  # "ssm:/path" or "env:VAR" only
    scopes: list[str] = Field(default_factory=list)
    extra_params: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check(self) -> OAuthConfig:
        if not (https_or_local(self.authorize_url) and https_or_local(self.token_url)):
            raise ValueError("OAuth URLs must use https")
        if self.client_secret and not self.client_secret.startswith(("ssm:", "env:")):
            raise ValueError("client_secret must be an ssm: or env: reference, never the secret itself")
        return self


class UserAuthConfig(BaseModel):
    """Every caller uses their own credential for this server; `headers` are then used only to list its tools."""

    paste: bool = True  # people may paste a token on /connect
    scheme: Literal["bearer", "basic", "raw"] = "bearer"  # basic: the person enters email:token
    header: str = "Authorization"
    prefix: str = ""  # raw only: a word sent before the token, e.g. "Sentry-Bearer"
    help: str = ""
    help_url: str = ""
    oauth: OAuthConfig | None = None  # adds a "Sign in" button

    @model_validator(mode="after")
    def _check(self) -> UserAuthConfig:
        if not self.paste and self.oauth is None:
            raise ValueError("user_auth needs paste: true or an oauth section")
        if self.help_url and not self.help_url.startswith("https://"):
            raise ValueError("help_url must use https")
        return self


class AwsAuthConfig(BaseModel):
    """Sign requests with SigV4 as `role`, for MCP servers hosted by AWS. Everyone shares this role, so it must only
    be able to read."""

    role: str  # ARN, "env:VAR" or "ssm:/path"
    region: str = "us-east-1"
    service: str = "aws-mcp"
    # Tools the server marks as able to write, which this role makes read-only. IAM enforces it, not the gateway.
    read_only_tools: list[str] = Field(default_factory=list)


class UpstreamServerConfig(BaseModel):
    name: str
    transport: TransportKind
    url: str | None = None  # literal, "ssm:/path" or "env:VAR" (an internal address, kept out of the repository)
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)  # values may be "ssm:/path" or "env:VAR"
    target: str | None = None  # "module:attr" for inprocess
    protocol: str = "auto"  # auto | legacy | a pinned modern version
    timeout_s: float = 25.0
    enabled: bool = True
    read_only: bool = False  # register only the tools this server itself marks read-only
    user_auth: UserAuthConfig | None = None  # each caller connects their own account
    aws_auth: AwsAuthConfig | None = None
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
        # A referenced address is checked when it is read: see UpstreamManager._url.
        safe = self.transport is TransportKind.http and (is_reference(self.url) or https_or_local(self.url or ""))
        if (self.user_auth or self.aws_auth) and not safe:
            raise ValueError(f"{self.name}: user_auth and aws_auth need transport http and an https url")
        if self.user_auth and self.aws_auth:
            raise ValueError(f"{self.name}: use user_auth or aws_auth, not both")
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


class DlpConfig(BaseModel):
    """Data-leak scanning of tool results and arguments (execution/dlp.py)."""

    results: Literal["mask", "off"] = "mask"
    arguments: Literal["block", "off"] = "block"
    detect: list[Literal["credentials", "payment_card", "us_ssn", "email"]] = Field(
        default_factory=lambda: ["credentials", "payment_card", "us_ssn"])


class SecurityConfig(BaseModel):
    pin_schemas: bool = True  # quarantine tools whose description/schema changed after first approval
    quarantine_suspicious: bool = True
    quarantine_new_tools: bool = False  # hold tools a known server adds later until an admin approves them
    max_description_chars: int = 1200
    require_confirm_for_destructive: bool = True
    allow_http_webhooks: bool = False  # only for local development
    dlp: DlpConfig = Field(default_factory=DlpConfig)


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
