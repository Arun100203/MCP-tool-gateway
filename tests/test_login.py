"""Sign-in with Cognito: a real MCP client signs in through a fake Cognito, and forged or foreign tokens fail."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import httpx
import httpx2
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata

from mcp_gateway.auth import JwtAuth
from mcp_gateway.config import load_gateway_config
from mcp_gateway.container import build_container
from mcp_gateway.entrypoints import aws
from mcp_gateway.errors import AuthError
from mcp_gateway.server import build_app
from mcp_gateway.storage.memory import LocalBlobStore, MemoryStore
from tests.conftest import make_settings
from tests.fake_login import FakeLogin
from tests.test_connections import _serve

GATEWAY = "https://gw.example.com"


@pytest.fixture
async def login():
    fake = FakeLogin()
    server, t, fake.url = await _serve(fake.app)
    yield fake
    server.should_exit = True
    t.join(5)


def _container(login, tmp_path, public_url=GATEWAY):
    return build_container(
        make_settings(auth_mode="both", jwt_issuer=login.issuer, jwt_audience="mcp-client,web-client",
                      login_url=login.url, login_web_client_id="web-client", public_url=public_url),
        load_gateway_config("config/gateway.yaml"), MemoryStore(), LocalBlobStore(tmp_path / "blobs"))


@pytest.fixture
def gw(login, tmp_path):
    return _container(login, tmp_path)


def bearer(token):
    return {"authorization": f"Bearer {token}"}


async def test_login_gives_identity_and_roles(gw, login):
    p = gw.auth.authenticate(bearer(login.access_token()))
    assert (p.subject, p.tenant, p.roles, p.auth_method) == ("alice-id", "default", ["default", "engineer"], "jwt")
    assert "admin" not in gw.auth.authenticate(bearer(login.access_token(**{"cognito:groups": None}))).roles
    gw.auth.authenticate(bearer(login.access_token(aud=f"{GATEWAY}/mcp")))
    raw, _ = gw.auth.api_keys.create("default", "script", ["engineer"])
    assert gw.auth.authenticate(bearer(raw)).subject == "script"  # keys still work


@pytest.mark.parametrize("claims", [
    {"client_id": "other-app"}, {"aud": "https://other.example.com/mcp"}, {"token_use": "id"}, {"exp": 1000},
    {"iss": "https://evil.example.com"}, {"client_id": None}, {"client_id": None, "aud": "other-app"}, {"sub": None}])
async def test_tokens_for_someone_or_something_else_are_refused(gw, login, claims):
    with pytest.raises(AuthError):
        gw.auth.authenticate(bearer(login.access_token(**claims)))


async def test_forged_tokens_are_refused(gw, login):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    good = login.access_token()
    head, body, sig = good.split(".")
    unsigned = "eyJhbGciOiJub25lIiwia2lkIjoiazEifQ"  # {"alg":"none","kid":"k1"}
    for bad in (login.access_token(key=other), f"{unsigned}.{body}.", f"{head}.{body}.{sig[:-6]}AAAAAA", "ey.a.b"):
        with pytest.raises(AuthError):
            gw.auth.authenticate(bearer(bad))


def test_a_missing_client_list_stops_the_gateway():
    with pytest.raises(ValueError, match="MGW_JWT_AUDIENCE"):
        JwtAuth("https://issuer.example.com", " , ", "t", "r")


async def test_authorizer_lets_the_app_answer_401_for_an_expired_login(gw, login, monkeypatch):
    monkeypatch.setattr(aws, "_authn", gw.auth)
    ok = aws.authorizer_handler({"headers": bearer(login.access_token())}, None)
    assert ok["isAuthorized"] and ok["context"]["subject"] == "alice-id"
    expired = bearer(login.access_token(exp=1000))
    assert aws.authorizer_handler({"headers": expired}, None) == {"isAuthorized": True, "context": {}}
    for h in ({}, bearer("mgw_x_wrongwrongwrongwrong"), bearer("junk")):
        assert aws.authorizer_handler({"headers": h}, None) == {"isAuthorized": False}
    gw.auth.trust_authorizer = True  # as in the API Lambda: no identity from the authorizer means no access
    for ctx in ({}, None, {"roles": "admin"}):
        with pytest.raises(AuthError):
            gw.auth.authenticate(expired, ctx)


class Memory:
    def __init__(self):
        self.tokens = None
        self.info = OAuthClientInformationFull(client_id="mcp-client", token_endpoint_auth_method="none",
                                               redirect_uris=["http://localhost:8765/callback"])

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.info

    async def set_client_info(self, info):
        self.info = info


async def test_mcp_client_signs_in_and_renews(login, tmp_path):
    holder = {}
    server, t, base = await _serve(build_app(lambda: holder["c"]))
    holder["c"] = _container(login, tmp_path, public_url=base)
    seen, store = [], Memory()

    async def open_browser(url):
        async with httpx.AsyncClient() as http:
            seen.append((url, (await http.get(url)).headers["location"]))

    async def callback():
        q = parse_qs(urlparse(seen[-1][1]).query)
        return AuthorizationCodeResult(code=q["code"][0], state=q["state"][0])

    async def call():
        auth = OAuthClientProvider(
            f"{base}/mcp", OAuthClientMetadata(redirect_uris=["http://localhost:8765/callback"],
                                               token_endpoint_auth_method="none"), store, open_browser, callback)
        async with httpx2.AsyncClient(auth=auth) as http:
            async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as client:
                return [x.name for x in (await client.list_tools()).tools]

    try:
        assert await call() == ["tool_gateway"]
        asked = parse_qs(urlparse(seen[0][0]).query)
        assert asked["resource"] == [f"{base}/mcp"] and asked["code_challenge_method"] == ["S256"]
        assert await call() == ["tool_gateway"] and len(seen) == 1  # no second sign-in
        async with httpx.AsyncClient(base_url=base) as http:
            r = await http.post("/mcp", headers=bearer(login.access_token(exp=1000)), json={})
            assert r.status_code == 401 and "/.well-known/oauth-protected-resource/mcp" in r.headers["www-authenticate"]
            meta = (await http.get("/.well-known/oauth-protected-resource")).json()
            assert meta["resource"] == f"{base}/mcp" and meta["authorization_servers"] == [login.issuer]
            page = await http.get("/connect")
            assert '"client": "web-client"' in page.text and f"'self' {login.url};" in page.headers[
                "content-security-policy"]
    finally:
        server.should_exit = True
        t.join(5)


async def test_without_login_nothing_is_advertised(container):
    server, t, base = await _serve(build_app(lambda: container))
    try:
        async with httpx.AsyncClient(base_url=base) as http:
            assert (await http.get("/.well-known/oauth-protected-resource")).status_code == 404
            assert "resource_metadata" not in (await http.post("/mcp", json={})).headers["www-authenticate"]
            assert "const LOGIN=null;" in (await http.get("/connect")).text
    finally:
        server.should_exit = True
        t.join(5)
