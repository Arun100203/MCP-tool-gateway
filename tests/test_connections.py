"""Everyone uses their own upstream account: two people must never see each other's data."""

from __future__ import annotations

import asyncio
import json
import threading
from urllib.parse import parse_qs, urlparse

import anyio
import boto3
import httpx
import pytest
import uvicorn
from moto import mock_aws

from mcp_gateway.auth.connections import User, _sha
from mcp_gateway.config import OAuthConfig, UpstreamServerConfig, load_gateway_config
from mcp_gateway.container import build_container
from mcp_gateway.errors import GatewayError
from mcp_gateway.models import JobStatus, Principal
from mcp_gateway.registry.sync import sync_registry
from mcp_gateway.server import build_app
from mcp_gateway.storage.memory import LocalBlobStore, MemoryStore
from tests.conftest import make_settings
from tests.fake_company import FakeCompany
from tests.test_http import _free_port

ALICE = Principal(subject="alice", roles=["engineer"])
BOB = Principal(subject="bob", roles=["engineer"])
ADMIN = Principal(subject="boss", roles=["admin", "default"])


async def _serve(app):
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    return server, t, f"http://127.0.0.1:{port}"


@pytest.fixture
async def company():
    fake = FakeCompany()
    server, t, fake.url = await _serve(fake.app)
    yield fake
    server.should_exit = True
    t.join(5)


@pytest.fixture
async def gw(tmp_path, company, monkeypatch):
    monkeypatch.setenv("MGW_USER_TOKEN_KEY", "unit-test-user-token-key-0123456789")
    monkeypatch.setenv("COMPANY_SERVICE", "Bearer service-token")
    monkeypatch.setenv("COMPANY_EXTRA", "shared-extra-secret")
    monkeypatch.setenv("COMPANY_CLIENT_SECRET", "client-secret-value")
    cfg = load_gateway_config("config/gateway.yaml")
    cfg.upstreams = [UpstreamServerConfig.model_validate({
        "name": "company", "transport": "http", "url": f"{company.url}/mcp",
        "headers": {"authorization": "env:COMPANY_SERVICE", "X-Extra-Key": "env:COMPANY_EXTRA", "X-Toolset": "all"},
        "user_auth": {"oauth": {"authorize_url": f"{company.url}/authorize", "token_url": f"{company.url}/token",
                                "client_id": "client-1", "client_secret": "env:COMPANY_CLIENT_SECRET",
                                "scopes": ["read"]}}})]
    cfg.roles["engineer"].allow = ["company.*"]
    c = build_container(make_settings(public_url="https://gw.example.com"), cfg, MemoryStore(),
                        LocalBlobStore(tmp_path / "blobs"))
    report = await sync_registry(c.config, c.store, c.upstreams, c.index, c.counter)
    assert report.servers["company"]["ok"]
    company.seen.clear()
    return c


def data(out):
    """The tool's own answer, wherever the normalizer put it."""
    return out.get("structured") or out["content"][0].get("data") or json.loads(out["content"][0]["text"])


async def whoami(c, p, **kw):
    out, err = await c.gateway.handle(p, {"action": "execute", "tool": "company.whoami", **kw})
    return out["error"]["code"] if err else data(out)["me"]


async def sign_in(c, company, p, person):
    company.next_person = person
    started = c.connections.start(User.of(p), "company")
    async with httpx.AsyncClient() as http:
        back = urlparse((await http.get(started["url"])).headers["location"])
    q = parse_qs(back.query)
    assert back.netloc == "gw.example.com" and back.path == "/oauth/callback"
    await c.connections.finish(User.of(p), "company", q["state"][0], q["code"][0])


async def test_each_person_uses_their_own_token_and_never_the_shared_one(gw, company):
    await gw.connections.paste(User.of(ALICE), "company", "alice-token")
    assert await whoami(gw, ALICE) == "alice"
    company.seen.clear()
    assert await whoami(gw, BOB) == "connect_required" and company.seen == []  # nothing was even sent
    await gw.connections.paste(User.of(BOB), "company", "bob-token")
    results: dict[int, str] = {}

    async def one(i):
        results[i] = await whoami(gw, ALICE if i % 2 else BOB)

    async with anyio.create_task_group() as tg:
        for i in range(20):
            tg.start_soon(one, i)
    assert all(v == ("alice" if i % 2 else "bob") for i, v in results.items())
    for h in company.seen:
        assert h["authorization"] in ("Bearer alice-token", "Bearer bob-token")
        assert "x-extra-key" not in h and h["x-toolset"] == "all"  # shared secrets dropped, plain settings kept


async def test_same_name_in_another_tenant_is_another_person(gw):
    await gw.connections.paste(User.of(ALICE), "company", "alice-token")
    assert await whoami(gw, Principal(subject="alice", tenant="other", roles=["engineer"])) == "connect_required"
    assert _sha("a", "bc") != _sha("ab", "c")


async def test_code_action_uses_the_callers_account(gw):
    await gw.connections.paste(User.of(ALICE), "company", "alice-token")
    req = {"action": "code", "code": "call('company.whoami', {})['me']"}
    assert (await gw.gateway.handle(ALICE, req))[0]["structured"] == "alice"
    out, err = await gw.gateway.handle(BOB, req)
    assert err and "connect_required" in out["error"]["message"]


async def test_jobs_run_as_their_owner_and_stay_private(gw):
    await gw.connections.paste(User.of(ALICE), "company", "alice-token")
    req = {"action": "execute", "tool": "company.slow_report", "mode": "async", "idempotency_key": "monthly"}
    out, err = await gw.gateway.handle(BOB, req)
    assert err and out["error"]["code"] == "connect_required"  # told now, not after the job fails
    out, _ = await gw.gateway.handle(ALICE, req)
    job_id = out["job"]["job_id"]
    for _ in range(100):
        if gw.store.get_job(job_id).status is JobStatus.SUCCEEDED:
            break
        await asyncio.sleep(0.05)
    out, _ = await gw.gateway.handle(ALICE, {"action": "job", "job_id": job_id, "op": "result"})
    assert data(out) == {"private_report_of": "alice"}
    for other in (BOB, ADMIN):
        for op in ("status", "result", "cancel"):
            out, err = await gw.gateway.handle(other, {"action": "job", "job_id": job_id, "op": op})
            assert err and out["error"]["code"] == "not_found"
    await gw.connections.paste(User.of(BOB), "company", "bob-token")
    out, _ = await gw.gateway.handle(BOB, req)  # same idempotency key, other person: a job of their own
    assert out["job"]["job_id"] != job_id


async def test_rejected_token_asks_to_reconnect_and_blocks_nobody_else(gw, company):
    with pytest.raises(GatewayError, match="did not accept"):
        await gw.connections.paste(User.of(BOB), "company", "wrong-token")
    await gw.connections.paste(User.of(ALICE), "company", "alice-token")
    await gw.connections.paste(User.of(BOB), "company", "bob-token")
    del company.people["Bearer bob-token"]
    for _ in range(7):  # more than the circuit breaker threshold
        assert await whoami(gw, BOB) == "connect_required"
    assert await whoami(gw, ALICE) == "alice"


async def test_oauth_sign_in_refresh_and_disconnect(gw, company):
    await sign_in(gw, company, ALICE, "alice")
    await sign_in(gw, company, BOB, "bob")
    assert (await whoami(gw, ALICE), await whoami(gw, BOB)) == ("alice", "bob")
    company.revoke_access_tokens()  # expired early: refreshed after the 401, once, even for parallel calls
    before = company.refresh_calls
    got: list[str] = []

    async def one():
        got.append(await whoami(gw, ALICE))

    async with anyio.create_task_group() as tg:
        for _ in range(8):
            tg.start_soon(one)
    assert got == ["alice"] * 8 and company.refresh_calls == before + 1
    company.refresh.clear()
    company.revoke_access_tokens()
    assert await whoami(gw, ALICE) == "connect_required"
    assert gw.connections.disconnect_all(User.of(BOB)) == ["company"]
    assert await whoami(gw, BOB) == "connect_required"


async def test_expired_token_is_refreshed_before_the_call(gw, company):
    company.expires_in = 30  # inside the safety margin
    await sign_in(gw, company, ALICE, "alice")
    company.expires_in = 3600
    assert await whoami(gw, ALICE) == "alice" and company.refresh_calls == 1
    assert await whoami(gw, ALICE) == "alice" and company.refresh_calls == 1


async def test_disconnect_during_refresh_is_not_undone(gw, company):
    await sign_in(gw, company, ALICE, "alice")
    cfg = gw.config.upstream("company")
    cred, blob = gw.connections._load(cfg, User.of(ALICE))
    gw.connections.disconnect(User.of(ALICE), "company")
    with pytest.raises(GatewayError):
        await gw.connections._refresh(cfg, cfg.user_auth.oauth, User.of(ALICE), cred, blob)
    assert gw.connections._load(cfg, User.of(ALICE)) is None


async def test_sign_in_cannot_be_finished_by_someone_else_or_twice(gw, company):
    async def begin(p, person):
        company.next_person = person
        url = gw.connections.start(User.of(p), "company")["url"]
        async with httpx.AsyncClient() as http:
            q = parse_qs(urlparse((await http.get(url)).headers["location"]).query)
        return q["state"][0], q["code"][0]

    state, code = await begin(BOB, "alice")  # Bob sends Alice his link and she signs in
    with pytest.raises(GatewayError, match="someone else"):
        await gw.connections.finish(User.of(ALICE), "company", state, code)
    with pytest.raises(GatewayError, match="already used"):
        await gw.connections.finish(User.of(BOB), "company", state, code)
    state, code = await begin(ALICE, "alice")
    await gw.connections.finish(User.of(ALICE), "company", state, code)
    with pytest.raises(GatewayError, match="already used"):
        await gw.connections.finish(User.of(ALICE), "company", state, code)
    assert await whoami(gw, BOB) == "connect_required"


async def test_stored_tokens_are_encrypted_and_bound_to_owner_and_host(gw):
    await gw.connections.paste(User.of(ALICE), "company", "alice-token")
    a, b = _sha(*User.of(ALICE)), _sha(*User.of(BOB))
    blob = gw.store.get_credential(a, "company")
    assert "alice" not in blob and "token" not in blob
    gw.store.put_credential(b, "company", blob)  # a database writer copies Alice's record to Bob
    assert await whoami(gw, BOB) == "connect_required"
    up = gw.config.upstream("company")
    up.url = up.url.replace("127.0.0.1", "localhost")  # the server moved to another host: do not send it there
    assert await whoami(gw, ALICE) == "connect_required"


@pytest.mark.parametrize("bad", ["short", "abc\r\nX-Evil: 1234", "with space token", "x" * 9000, "tokén-unicode"])
async def test_bad_tokens_are_refused(gw, company, bad):
    with pytest.raises(GatewayError):
        await gw.connections.paste(User.of(ALICE), "company", bad)
    assert company.seen == []


async def test_http_api_and_pages(gw, company, caplog):
    caplog.set_level("INFO")
    keys = {s: gw.auth.api_keys.create("default", s, ["engineer"])[0] for s in ("alice", "bob")}
    server, t, base = await _serve(build_app(lambda: gw))
    try:
        async with httpx.AsyncClient(base_url=base) as http:
            a, b = ({"authorization": f"Bearer {keys[s]}"} for s in ("alice", "bob"))
            for path in ("/connect", "/oauth/callback?code=%3Cscript%3Ex&state=1"):
                r = await http.get(path)
                assert r.status_code == 200 and "<script>x" not in r.text
                assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
                assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"
            assert (await http.get("/v1/connections")).status_code == 401
            r = await http.post("/v1/connections/company/token", headers=a, json={"token": "alice-token"})
            assert r.json() == {"ok": True}
            mine = (await http.get("/v1/connections", headers=a)).json()["connections"]
            theirs = (await http.get("/v1/connections", headers=b)).json()["connections"]
            assert mine[0]["connected"] and not theirs[0]["connected"] and "alice-token" not in json.dumps(mine)
            r = await http.delete("/v1/connections/company", headers=b)
            assert r.json()["removed"] is False
            assert (await http.get("/v1/connections", headers=a)).json()["connections"][0]["connected"]
            for path, body in (("company/token", {}), ("company/finish", {"state": "x"}), ("company/token", [1])):
                assert (await http.post(f"/v1/connections/{path}", headers=a, json=body)).status_code == 400
            assert (await http.post("/v1/connections/nope/start", headers=a)).status_code == 404
    finally:
        server.should_exit = True
        t.join(5)
    logged = " ".join(str(r.__dict__) for r in caplog.records)
    assert "connection.create" in logged and "alice-token" not in logged


def test_config_is_strict():
    base = {"name": "x", "transport": "http", "url": "https://x.example.com/mcp"}
    UpstreamServerConfig.model_validate({**base, "user_auth": {}})
    for bad in ({**base, "url": "http://x.example.com/mcp", "user_auth": {}}, {**base, "user_auth": {"paste": False}},
                {**base, "transport": "inprocess", "target": "a:b", "user_auth": {}}):
        with pytest.raises(ValueError):
            UpstreamServerConfig.model_validate(bad)
    ok = {"authorize_url": "https://a.example.com", "token_url": "https://a.example.com", "client_id": "c"}
    OAuthConfig.model_validate(ok)
    for bad in ({"client_secret": "written-in-the-file"}, {"token_url": "http://a.example.com"}):
        with pytest.raises(ValueError):
            OAuthConfig.model_validate({**ok, **bad})


def test_missing_encryption_key_fails_closed(gw, monkeypatch):
    monkeypatch.setenv("MGW_USER_TOKEN_KEY", "")
    gw.connections._cipher = None
    with pytest.raises(GatewayError, match="MGW_USER_TOKEN_KEY"):
        gw.connections.start(User.of(ALICE), "company")


def test_dynamodb_credentials():
    from mcp_gateway.storage.aws import DynamoStore

    with mock_aws():
        boto3.setup_default_session(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
        s = DynamoStore("t", "us-east-1")
        s.ensure_table()
        assert s.get_credential("o", "jira") is None and s.put_credential("o", "jira", "v1")
        assert not s.put_credential("o", "jira", "v3", replaces="v2") and s.get_credential("o", "jira") == "v1"
        assert s.put_credential("o", "jira", "v2", replaces="v1") and s.list_credentials("o") == ["jira"]
        assert s.list_credentials("other") == [] and s.list_keys() == []
        assert s.delete_credential("o", "jira") and not s.delete_credential("o", "jira")
        assert not s.put_credential("o", "jira", "v3", replaces="v2")  # deleted meanwhile
        s.cache_put("k", "v", 60)
        assert s.cache_pop("k") == "v" and s.cache_pop("k") is None
        s.cache_put("old", "v", -5)
        assert s.cache_pop("old") is None
    boto3.DEFAULT_SESSION = None
