"""A fake Cognito: discovery, sign-in page (signs in at once), token endpoint and signing keys."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

CLIENTS = {"mcp-client": "http://localhost:8765/callback", "web-client": None}  # None: any redirect (local trial)


class FakeLogin:
    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.url = ""  # set once the port is known
        self.person: dict[str, Any] = {"sub": "alice-id", "cognito:groups": ["engineer"]}
        self.codes: dict[str, dict[str, Any]] = {}
        self.refresh: dict[str, dict[str, Any]] = {}
        self.lifetime = 3600
        self.app = Starlette(routes=[
            Route("/pool/.well-known/openid-configuration", self.discovery),
            Route("/pool/.well-known/jwks.json", self.jwks),
            Route("/oauth2/authorize", self.authorize), Route("/oauth2/token", self.token, methods=["POST"])])

    @property
    def issuer(self) -> str:
        return f"{self.url}/pool"

    def access_token(self, key: Any = None, **claims: Any) -> str:
        body = {"iss": self.issuer, "client_id": "mcp-client", "token_use": "access", "scope": "openid",
                "exp": time.time() + self.lifetime, "jti": secrets.token_hex(8), **self.person, **claims}
        return jwt.encode({k: v for k, v in body.items() if v is not None}, key or self.key, "RS256",
                          headers={"kid": "k1"})

    async def discovery(self, _: Request) -> JSONResponse:
        return JSONResponse({
            "issuer": self.issuer, "authorization_endpoint": f"{self.url}/oauth2/authorize",
            "token_endpoint": f"{self.url}/oauth2/token", "jwks_uri": f"{self.issuer}/.well-known/jwks.json",
            "response_types_supported": ["code"], "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"], "scopes_supported": ["openid", "email", "phone"]})

    async def jwks(self, _: Request) -> JSONResponse:
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return JSONResponse({"keys": [{**public, "kid": "k1", "alg": "RS256", "use": "sig"}]})

    async def authorize(self, r: Request) -> Any:
        q = r.query_params
        registered = CLIENTS.get(q["client_id"], "unknown")
        if registered not in (None, q["redirect_uri"]) or q["scope"] != "openid":
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        code = secrets.token_hex(8)
        self.codes[code] = {"q": dict(q), "person": dict(self.person)}
        return RedirectResponse(f"{q['redirect_uri']}?{urlencode({'code': code, 'state': q['state']})}")

    async def token(self, r: Request) -> JSONResponse:
        f = await r.form()
        cors = {"Access-Control-Allow-Origin": "*"}
        if f["grant_type"] == "refresh_token":
            grant = self.refresh.get(str(f["refresh_token"]))
        else:
            grant = self.codes.pop(str(f["code"]), None)
            digest = base64.urlsafe_b64encode(hashlib.sha256(str(f["code_verifier"]).encode()).digest())
            if grant and (grant["q"]["code_challenge"] != digest.rstrip(b"=").decode()
                          or grant["q"]["redirect_uri"] != f["redirect_uri"]):
                grant = None
        if not grant or grant["q"]["client_id"] != f["client_id"]:
            return JSONResponse({"error": "invalid_grant"}, status_code=400, headers=cors)
        out = {"access_token": self.access_token(client_id=f["client_id"], aud=grant["q"].get("resource"),
                                                 **grant["person"]),
               "expires_in": self.lifetime, "token_type": "Bearer"}
        if f["grant_type"] != "refresh_token":
            out["refresh_token"] = secrets.token_hex(12)
            self.refresh[out["refresh_token"]] = grant
        return JSONResponse(out, headers=cors)
