"""Authentication (API keys, Cognito/OIDC JWTs), RBAC policy and rate limiting."""

from __future__ import annotations

import contextvars
import fnmatch
import hashlib
import hmac
import secrets
import time
from typing import Any

from mcp_gateway.config import GatewayConfig, Settings
from mcp_gateway.errors import AuthError, ForbiddenError, RateLimitedError
from mcp_gateway.models import ApiKeyRecord, Principal, ToolRecord
from mcp_gateway.secrets import SecretResolver
from mcp_gateway.storage.base import Store

current_principal: contextvars.ContextVar[Principal | None] = contextvars.ContextVar("principal", default=None)

KEY_PREFIX = "mgw"


# ---------------------------------------------------------------------------------------------------------- API keys
class ApiKeyAuth:
    """Keys look like mgw_<key_id>_<secret>. Only an HMAC-SHA256 (with a server-side pepper) of the secret is
    stored, so a leaked table does not leak usable keys."""

    def __init__(self, store: Store, pepper: str) -> None:
        if not pepper or len(pepper) < 16:
            raise ValueError("API key pepper must be at least 16 characters (MGW_API_KEY_PEPPER or SSM)")
        self.store = store
        self.pepper = pepper.encode()
        self._cache: dict[str, tuple[Principal, float]] = {}

    def _hash(self, secret: str) -> str:
        return hmac.new(self.pepper, secret.encode(), hashlib.sha256).hexdigest()

    def create(self, tenant: str, subject: str, roles: list[str], ttl_days: int | None = None,
               description: str = "") -> tuple[str, ApiKeyRecord]:
        key_id = secrets.token_hex(6)
        secret = secrets.token_urlsafe(32).replace("_", "x")
        rec = ApiKeyRecord(key_id=key_id, key_hash=self._hash(secret), tenant=tenant, subject=subject, roles=roles,
                           expires_at=time.time() + ttl_days * 86400 if ttl_days else None, description=description)
        self.store.put_key(rec)
        return f"{KEY_PREFIX}_{key_id}_{secret}", rec

    def register_raw(self, raw: str, tenant: str, subject: str, roles: list[str]) -> ApiKeyRecord:
        """Register a pre-generated key (local development bootstrap)."""
        parts = raw.split("_", 2)
        if len(parts) != 3 or parts[0] != KEY_PREFIX or len(parts[2]) < 16:
            raise ValueError("dev key must look like mgw_<id>_<secret of 16+ chars>")
        rec = ApiKeyRecord(key_id=parts[1], key_hash=self._hash(parts[2]), tenant=tenant, subject=subject,
                           roles=roles, description="dev bootstrap key")
        self.store.put_key(rec)
        return rec

    def revoke(self, key_id: str) -> bool:
        rec = self.store.get_key(key_id)
        if not rec:
            return False
        rec.disabled = True
        self.store.put_key(rec)
        self._cache.clear()
        return True

    def verify(self, raw: str) -> Principal:
        cached = self._cache.get(raw)
        if cached and cached[1] > time.time():
            return cached[0]
        parts = raw.split("_", 2)
        if len(parts) != 3 or parts[0] != KEY_PREFIX:
            raise AuthError("malformed API key")
        rec = self.store.get_key(parts[1])
        if rec is None or not hmac.compare_digest(rec.key_hash, self._hash(parts[2])):
            raise AuthError("invalid API key")
        if rec.disabled:
            raise AuthError("API key revoked")
        if rec.expires_at and rec.expires_at < time.time():
            raise AuthError("API key expired")
        p = Principal(subject=rec.subject, tenant=rec.tenant, roles=rec.roles, key_id=rec.key_id,
                      auth_method="api_key")
        if len(self._cache) > 5000:
            self._cache.clear()
        self._cache[raw] = (p, time.time() + 60)
        return p


# --------------------------------------------------------------------------------------------------------------- JWT
class JwtAuth:
    """Verifies Cognito (or any OIDC) access tokens against the issuer's JWKS."""

    def __init__(self, issuer: str, audience: str, tenant_claim: str, roles_claim: str, public_url: str = "") -> None:
        import jwt

        self.issuer = issuer.rstrip("/")
        self.clients = {a.strip() for a in audience.split(",") if a.strip()}
        if not self.clients:
            raise ValueError("MGW_JWT_AUDIENCE is required: without it, a token issued for any other app would work")
        base = public_url.rstrip("/")
        self.resources = {base, f"{base}/", f"{base}/mcp"} if base else set()
        self.tenant_claim = tenant_claim
        self.roles_claim = roles_claim
        self._jwks = jwt.PyJWKClient(f"{self.issuer}/.well-known/jwks.json", cache_keys=True, lifespan=3600,
                                      timeout=5)

    def verify(self, token: str) -> Principal:
        import jwt

        try:
            key = self._jwks.get_signing_key_from_jwt(token)
            claims: dict[str, Any] = jwt.decode(token, key.key, algorithms=["RS256"], issuer=self.issuer,
                                                options={"require": ["exp", "iss", "sub"], "verify_aud": False})
        except jwt.PyJWTError as e:
            raise AuthError(f"invalid token: {e}") from e
        if claims.get("token_use", "access") != "access":
            raise AuthError("send the access token, not the ID token")
        aud = claims.get("aud") or []
        auds = {aud} if isinstance(aud, str) else set(aud)
        client = claims.get("client_id")
        if client:  # Cognito: client_id names the app; aud is there only when the client asked for a resource
            valid = client in self.clients and (not auds or bool(auds & (self.resources | self.clients)))
        else:
            valid = bool(auds & self.clients)
        if not valid:
            raise AuthError("this token was issued for another application")
        roles = claims.get(self.roles_claim) or []
        if isinstance(roles, str):
            roles = roles.split()
        scopes = str(claims.get("scope", "")).split()
        roles = sorted(set(roles) | {s.split("/")[-1] for s in scopes if s.endswith("/admin")} | {"default"})
        return Principal(subject=str(claims["sub"]), tenant=str(claims.get(self.tenant_claim, "default")),
                         roles=roles, auth_method="jwt")


# ------------------------------------------------------------------------------------------------------ Authenticator
class Authenticator:
    def __init__(self, settings: Settings, store: Store, secrets_: SecretResolver) -> None:
        self.mode = settings.auth_mode
        self.trust_authorizer = settings.trust_apigw_authorizer
        self.api_keys: ApiKeyAuth | None = None
        self.jwt: JwtAuth | None = None
        if self.mode in ("api_key", "both"):
            self.api_keys = ApiKeyAuth(store, secrets_.resolve(settings.api_key_pepper_ref))
        if self.mode in ("jwt", "both") and settings.jwt_issuer:
            self.jwt = JwtAuth(settings.jwt_issuer, settings.jwt_audience, settings.jwt_tenant_claim,
                               settings.jwt_roles_claim, settings.public_url)

    def is_login_token(self, headers: dict[str, str]) -> bool:
        """A login token rather than an API key. Says nothing about whether it is valid."""
        auth = headers.get("authorization", "")
        return self.jwt is not None and auth.lower().startswith("bearer ey") and auth.count(".") == 2

    def authenticate(self, headers: dict[str, str], authorizer_ctx: dict[str, Any] | None = None) -> Principal:
        if self.mode == "disabled":
            return Principal(subject="local-dev", tenant="default", roles=["default", "admin"], auth_method="none")
        if self.trust_authorizer and authorizer_ctx and authorizer_ctx.get("subject"):
            roles = str(authorizer_ctx.get("roles", "default")).split(",")
            return Principal(subject=str(authorizer_ctx["subject"]),
                             tenant=str(authorizer_ctx.get("tenant", "default")), roles=roles,
                             key_id=authorizer_ctx.get("key_id") or None, auth_method="apigw")
        api_key = headers.get("x-api-key", "")
        auth = headers.get("authorization", "")
        bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if bearer.startswith(KEY_PREFIX + "_"):
            api_key, bearer = bearer, ""
        if api_key and self.api_keys:
            return self.api_keys.verify(api_key)
        if bearer and self.jwt:
            return self.jwt.verify(bearer)
        raise AuthError("missing credentials: send 'Authorization: Bearer <token>' or 'x-api-key'")


# ------------------------------------------------------------------------------------------------------------ Policy
class Policy:
    """RBAC/ABAC over tool ids with glob patterns. Deny wins. Tenant rules and role rules must both allow."""

    def __init__(self, config: GatewayConfig) -> None:
        self.config = config

    @staticmethod
    def _match(tool_id: str, patterns: list[str]) -> bool:
        return any(fnmatch.fnmatchcase(tool_id, p) for p in patterns)

    def can_see(self, p: Principal, tool: ToolRecord) -> bool:
        if tool.disabled or tool.quarantined:
            return False
        tenant = self.config.tenant(p.tenant)
        if self._match(tool.id, tenant.deny) or not self._match(tool.id, tenant.allow):
            return False
        roles = [self.config.roles[r] for r in p.roles if r in self.config.roles]
        if not roles:
            return False
        if any(self._match(tool.id, r.deny) for r in roles):
            return False
        return any(self._match(tool.id, r.allow) for r in roles)

    def can_run_destructive(self, p: Principal) -> bool:
        return any(self.config.roles[r].allow_destructive for r in p.roles if r in self.config.roles)

    def is_admin(self, p: Principal) -> bool:
        return any(self.config.roles[r].admin for r in p.roles if r in self.config.roles)

    def require_admin(self, p: Principal) -> None:
        if not self.is_admin(p):
            raise ForbiddenError("admin role required")

    def policy_key(self, p: Principal) -> str:
        return f"{p.tenant}|{','.join(sorted(p.roles))}"


class RateLimiter:
    """Fixed one-minute window per API key / subject, stored in the Store (DynamoDB atomic counter on AWS)."""

    def __init__(self, store: Store, config: GatewayConfig) -> None:
        self.store = store
        self.config = config

    def check(self, p: Principal) -> None:
        limit = self.config.tenant(p.tenant).rate_limit_per_min
        if limit <= 0:
            return
        window = int(time.time() // 60)
        n = self.store.incr_window(f"{p.tenant}:{p.key_id or p.subject}:{window}", ttl_s=120)
        if n > limit:
            raise RateLimitedError(f"rate limit of {limit} requests/minute exceeded; retry after the next minute")
