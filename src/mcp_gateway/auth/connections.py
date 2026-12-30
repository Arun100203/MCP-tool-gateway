"""Each person's own credentials for upstream servers that set `user_auth`.

Two ways to connect: paste a token, or sign in with OAuth 2.0 (authorization code + PKCE). A credential belongs to one
(tenant, subject) and one upstream. It is encrypted with AES-256-GCM before it is stored, and the owner, the upstream
name and the upstream host are authenticated with it, so a record copied to another person or server does not decrypt.

There is no fallback to a shared credential: without a connection, a call fails with `connect_required`.

OAuth sign-in cannot be used to attach a victim's account to an attacker's gateway identity: the callback page only
hands the code to the /connect page that started the sign-in, and `finish` is an authenticated call that must come
from the same person as `start`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets as pysecrets
import time
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple
from urllib.parse import urlencode, urlparse

import anyio
import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel

from mcp_gateway.config import GatewayConfig, OAuthConfig, UpstreamServerConfig, UserAuthConfig
from mcp_gateway.errors import (
    ConnectRequiredError,
    ForbiddenError,
    GatewayError,
    InvalidArgumentsError,
    NotFoundError,
    UpstreamError,
)
from mcp_gateway.logging import get_logger, log_event
from mcp_gateway.models import Principal
from mcp_gateway.secrets import SecretResolver
from mcp_gateway.storage.base import Store

log = get_logger(__name__)
STATE_TTL_S = 600
EXPIRY_MARGIN_S = 60
_TOKEN_RE = re.compile(r"^[\x21-\x7e]{8,8192}$")  # printable ASCII, no spaces: cannot inject a header


class User(NamedTuple):
    tenant: str
    subject: str

    @classmethod
    def of(cls, p: Principal) -> User:
        return cls(p.tenant, p.subject)


class Credential(BaseModel):
    kind: str  # token | oauth
    token: str
    refresh_token: str | None = None
    expires_at: float | None = None
    created_at: float = 0.0


def _sha(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()  # JSON keeps ("a","bc") and ("ab","c") apart


class UserConnections:
    def __init__(self, config: GatewayConfig, store: Store, secrets: SecretResolver, key_ref: str,
                 public_url: str) -> None:
        self.config = config
        self.store = store
        self.secrets = secrets
        self.key_ref = key_ref
        self.public_url = public_url.rstrip("/")
        self.probe: Callable[[str, dict[str, str]], Awaitable[bool]] | None = None  # set by the container
        self._cipher: AESGCM | None = None

    # ------------------------------------------------------------------------------------------ encryption
    def _aead(self) -> AESGCM:
        if self._cipher is None:
            key = self.secrets.resolve(self.key_ref)
            if len(key) < 32:
                raise GatewayError("personal connections need MGW_USER_TOKEN_KEY (32+ random characters)",
                                   code="not_configured")
            self._cipher = AESGCM(hashlib.sha256(key.encode()).digest())
        return self._cipher

    def _seal(self, data: str, context: str) -> str:
        nonce = os.urandom(12)
        return base64.b64encode(nonce + self._aead().encrypt(nonce, data.encode(), context.encode())).decode()

    def _open(self, blob: str, context: str) -> str | None:
        raw = base64.b64decode(blob)
        try:
            return self._aead().decrypt(raw[:12], raw[12:], context.encode()).decode()
        except InvalidTag:
            return None  # other owner, other host or a rotated key: the person has to connect again

    # ------------------------------------------------------------------------------------------ storage
    def _server(self, name: str) -> tuple[UpstreamServerConfig, UserAuthConfig]:
        cfg = self.config.upstream(name)
        if cfg is None or not cfg.enabled or cfg.user_auth is None:
            raise NotFoundError(f"'{name}' is not a server that people connect to")
        return cfg, cfg.user_auth

    def _context(self, cfg: UpstreamServerConfig, user: User) -> str:
        url = self.secrets.resolve(cfg.url)  # the real host, also when the address is a reference
        return _sha("credential", *user, cfg.name, urlparse(url).netloc.lower())

    def _load(self, cfg: UpstreamServerConfig, user: User) -> tuple[Credential, str] | None:
        blob = self.store.get_credential(_sha(*user), cfg.name)
        data = self._open(blob, self._context(cfg, user)) if blob else None
        return (Credential.model_validate_json(data), blob) if data and blob else None

    def _save(self, cfg: UpstreamServerConfig, user: User, cred: Credential, replaces: str | None = None) -> bool:
        blob = self._seal(cred.model_dump_json(), self._context(cfg, user))
        return self.store.put_credential(_sha(*user), cfg.name, blob, replaces=replaces)

    # ------------------------------------------------------------------------------------------ used by calls
    def _required(self, name: str, why: str) -> ConnectRequiredError:
        return ConnectRequiredError(f"{why} Ask the user to open {self.public_url}/connect in a browser and connect "
                                    f"'{name}', then retry. Never ask for the token in this chat.")

    def ensure(self, name: str, user: User) -> None:
        """Fail before a job is queued rather than after."""
        cfg, _ = self._server(name)
        if self._load(cfg, user) is None:
            raise self._required(name, f"You have not connected your own '{name}' account.")

    async def token(self, name: str, user: User, rejected: str | None = None) -> str:
        """The person's current token, refreshed when it expired or when the server just rejected it."""
        cfg, auth = self._server(name)
        found = self._load(cfg, user)
        if found is None:
            raise self._required(name, f"You have not connected your own '{name}' account.")
        cred, blob = found
        expired = cred.expires_at is not None and cred.expires_at - EXPIRY_MARGIN_S < time.time()
        if cred.token != rejected and not expired:
            return cred.token
        if not cred.refresh_token or auth.oauth is None:
            raise self._required(name, f"'{name}' no longer accepts your saved sign-in.")
        return await self._refresh(cfg, auth.oauth, user, cred, blob)

    @staticmethod
    def header(auth: UserAuthConfig, token: str) -> dict[str, str]:
        if auth.scheme == "basic":
            return {auth.header: "Basic " + base64.b64encode(token.encode()).decode()}
        return {auth.header: f"{auth.prefix} {token}".strip() if auth.scheme == "raw" else f"Bearer {token}"}

    async def _refresh(self, cfg: UpstreamServerConfig, oauth: OAuthConfig, user: User, cred: Credential,
                       blob: str) -> str:
        # Some providers allow each refresh token to be used once, so only one process may refresh at a time.
        lock = f"refresh:{_sha(*user, cfg.name, cred.token)}:{int(time.time() // 20)}"
        if self.store.incr_window(lock, ttl_s=60) > 1:
            for _ in range(24):
                await anyio.sleep(0.5)
                now = self._load(cfg, user)
                if now is None:
                    raise self._required(cfg.name, f"You have not connected your own '{cfg.name}' account.")
                if now[0].token != cred.token:
                    return now[0].token
            raise UpstreamError(f"could not renew your '{cfg.name}' sign-in; try again")
        fresh = await self._token_request(cfg.name, oauth, {"grant_type": "refresh_token",
                                                            "refresh_token": cred.refresh_token or ""})
        if fresh is None:
            now = self._load(cfg, user)
            if now is not None and now[0].token != cred.token:  # another process renewed it a moment ago
                return now[0].token
            raise self._required(cfg.name, f"Your '{cfg.name}' sign-in has ended.")
        fresh.refresh_token = fresh.refresh_token or cred.refresh_token
        fresh.created_at = cred.created_at
        if not self._save(cfg, user, fresh, replaces=blob):  # disconnected or reconnected meanwhile: that wins
            now = self._load(cfg, user)
            if now is None:
                raise self._required(cfg.name, f"You have not connected your own '{cfg.name}' account.")
            return now[0].token
        return fresh.token

    async def _token_request(self, name: str, oauth: OAuthConfig, form: dict[str, str]) -> Credential | None:
        """POST to the provider's token endpoint. None means the grant was refused. Never logs or returns secrets."""
        form = {**form, "client_id": self.secrets.resolve(oauth.client_id)}
        if oauth.client_secret:
            form["client_secret"] = self.secrets.resolve(oauth.client_secret)
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=False) as http:
                resp = await http.post(oauth.token_url, data=form, headers={"accept": "application/json"})
            body = resp.json()
        except (httpx.HTTPError, ValueError) as e:
            raise UpstreamError(f"could not reach the '{name}' sign-in service ({type(e).__name__})") from None
        if resp.status_code != 200 or not isinstance(body, dict):
            code = str(body.get("error", ""))[:40] if isinstance(body, dict) else ""
            log_event(log, "oauth token request refused", server=name, status=resp.status_code, reason=code)
            if code == "invalid_grant":
                return None
            raise UpstreamError(f"the '{name}' sign-in service refused the request", retryable=resp.status_code >= 500)
        token, lifetime = body.get("access_token"), body.get("expires_in")
        if not isinstance(token, str) or not _TOKEN_RE.match(token) or \
                str(body.get("token_type", "bearer")).lower() != "bearer":
            raise UpstreamError(f"the '{name}' sign-in service returned an unusable token", retryable=False)
        refresh = body.get("refresh_token")
        return Credential(kind="oauth", token=token, refresh_token=refresh if isinstance(refresh, str) else None,
                          expires_at=time.time() + float(lifetime) if lifetime else None, created_at=time.time())

    # ------------------------------------------------------------------------------------------ used by /connect
    def status(self, user: User, servers: set[str]) -> list[dict[str, Any]]:
        out = []
        for cfg in self.config.upstreams:
            if not cfg.enabled or cfg.user_auth is None or cfg.name not in servers:
                continue
            found = self._load(cfg, user)
            out.append({"server": cfg.name, "connected": found is not None, "kind": found[0].kind if found else None,
                        "can_paste": cfg.user_auth.paste, "can_sign_in": cfg.user_auth.oauth is not None,
                        "help": cfg.user_auth.help, "help_url": cfg.user_auth.help_url})
        return out

    async def paste(self, user: User, name: str, token: str) -> None:
        cfg, auth = self._server(name)
        if not auth.paste:
            raise InvalidArgumentsError(f"'{name}' needs a sign-in, not a pasted token")
        token = token.strip()
        if not _TOKEN_RE.match(token) or (auth.scheme == "basic" and ":" not in token):
            raise InvalidArgumentsError("this does not look like a valid token" if auth.scheme != "basic"
                                        else "enter it as email:token")
        self._aead()  # fail before the token is sent anywhere
        if self.probe and not await self.probe(name, self.header(auth, token)):
            raise InvalidArgumentsError(f"'{name}' did not accept this token")
        self._save(cfg, user, Credential(kind="token", token=token, created_at=time.time()))

    def start(self, user: User, name: str) -> dict[str, str]:
        _, auth = self._server(name)
        if auth.oauth is None:
            raise InvalidArgumentsError(f"'{name}' has no sign-in; paste a token instead")
        state, verifier = pysecrets.token_urlsafe(32), pysecrets.token_urlsafe(64)
        key = "oauth:" + _sha(state)
        self.store.cache_put(key, self._seal(json.dumps([*user, name, verifier]), key), ttl_s=STATE_TTL_S)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = {**auth.oauth.extra_params, "response_type": "code",
                 "client_id": self.secrets.resolve(auth.oauth.client_id), "redirect_uri": self.redirect_uri,
                 "scope": " ".join(auth.oauth.scopes), "state": state, "code_challenge": challenge,
                 "code_challenge_method": "S256"}
        return {"url": f"{auth.oauth.authorize_url}?{urlencode(query)}", "state": state}

    @property
    def redirect_uri(self) -> str:
        return f"{self.public_url}/oauth/callback"

    async def finish(self, user: User, name: str, state: str, code: str) -> None:
        cfg, auth = self._server(name)
        key = "oauth:" + _sha(state)
        blob = self.store.cache_pop(key)  # single use
        data = self._open(blob, key) if blob else None
        if data is None or auth.oauth is None:
            raise InvalidArgumentsError("this sign-in expired or was already used; start again")
        tenant, subject, server, verifier = json.loads(data)
        if (tenant, subject, server) != (user.tenant, user.subject, name):
            raise ForbiddenError("this sign-in was started by someone else")
        cred = await self._token_request(name, auth.oauth, {
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
            "code_verifier": verifier})
        if cred is None:
            raise InvalidArgumentsError("the sign-in was not accepted; start again")
        self._save(cfg, user, cred)

    def disconnect(self, user: User, name: str) -> bool:
        return self.store.delete_credential(_sha(*user), name)

    def disconnect_all(self, user: User) -> list[str]:
        """Offboarding: every stored credential of one person, including for servers no longer configured."""
        owner = _sha(*user)
        names = self.store.list_credentials(owner)
        for n in names:
            self.store.delete_credential(owner, n)
        return names
