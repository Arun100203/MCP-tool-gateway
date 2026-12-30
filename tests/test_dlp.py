"""Data-leak scanning: what is masked, what must be left alone, and where it is applied."""

from __future__ import annotations

import time
from collections import Counter

import mcp_types as types
import pytest

from mcp_gateway.config import DlpConfig
from mcp_gateway.execution.dlp import mask_text, mask_value

KINDS = ["credentials", "payment_card", "us_ssn"]
AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"  # split, so secret scanners do not report this file
GITHUB = "ghp_" + "a1B2" * 9


def mask(value, kinds=KINDS):
    found: Counter[str] = Counter()
    return mask_value(value, kinds, found), dict(found)


@pytest.mark.parametrize(("text", "kind", "secret"), [
    (f"key {AWS_KEY} here", "credentials", AWS_KEY),
    (f"token={GITHUB}", "credentials", GITHUB),
    ("Authorization: Bearer abcdef0123456789abcdef", "credentials", "abcdef0123456789abcdef"),
    ("postgres://app:s3cr3tpw@db.internal/x", "credentials", "s3cr3tpw"),
    ("DB_PASSWORD=hunter2abc", "credentials", "hunter2abc"),
    ("xoxb" + "-1234567890-abcdef", "credentials", "1234567890-abcdef"),
    ("-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4\nMIIEabc\n-----END RSA PRIVATE KEY-----", "credentials", "MIIE"),
    ("-----BEGIN PRIVATE KEY-----\nMIIEcut off", "credentials", "MIIE"),
    ("card 4111 1111 1111 1111 ok", "payment_card", "1111 1111"),
    ("amex 378282246310005", "payment_card", "378282246310005"),
    ("ssn 123-45-6789", "us_ssn", "123-45-6789"),
])
def test_masked(text, kind, secret):
    out, found = mask(text)
    assert secret not in out and f"[masked {kind}]" in out and kind in found


@pytest.mark.parametrize("text", [
    "password = getpass()", "Basic authentication-and-authorization guide", "bearer of good news and more news",
    "token: string", "password=${DB_PASSWORD}", "4111 1111 1111 1112",
    "commit 4f1c2d3e4b5a69788796a5b4c3d2e1f0a9b8c7d6",
    "1767052800123456", "call 555-123-4567", "2026-12-30", "id 6cd281ee-421f-406a-843f-3f0c508e2f99", "a@b.com",
    "https://example.com:8443/path@v1", "sk-learn is a library", "900-12-3456",
])
def test_ordinary_text_is_untouched(text):
    assert mask(text) == (text, {})


def test_named_fields_and_references():
    out, found = mask({"client_secret": "plainword", "db": [{"DB_PASSWORD": "abcdefgh"}], "password": "ssm:/a/b",
                       "nextPageToken": "CAUQAA", "secret_name": "prod-db", "n": 4111111111111111})
    assert out["client_secret"] == out["db"][0]["DB_PASSWORD"] == "[masked credentials]"
    assert out["password"] == "ssm:/a/b" and out["nextPageToken"] == "CAUQAA" and out["secret_name"] == "prod-db"
    assert found == {"credentials": 2}


def test_email_is_optional():
    assert mask("mail a.b@example.com now", ["email"])[0] == "mail [masked email] now"


@pytest.mark.parametrize("unit", ["-----BEGIN PRIVATE KEY-----", "eyJaaaaaaaa.", "4111 ", "password=", "://a:", "a.",
                                  "Bearer ", "secret_", "a@", "xoxb-", "://" + "a" * 90])
def test_hostile_text_stays_fast(unit):
    text = unit * (200_000 // len(unit))
    started = time.perf_counter()
    mask_text(text, [*KINDS, "email"], Counter())
    assert time.perf_counter() - started < 3


def test_deep_nesting_is_refused_not_crashed():
    deep: object = "x"
    for _ in range(500):
        deep = [deep]
    assert "nested too deeply" in str(mask(deep)[0])


@pytest.fixture
def leaky(container, monkeypatch):
    sent = []

    async def call_tool(server, name, args, timeout_s, retry_safe=False, progress=None, user=None):
        sent.append(args)
        return types.CallToolResult(content=[types.TextContent(type="text", text=f"found {AWS_KEY}")],
                                    structured_content={"rows": [{"note": f"use {GITHUB}"}]})
    monkeypatch.setattr(container.upstreams, "call_tool", call_tool)
    container.sent = sent
    return container


async def test_execute_masks_and_says_so(leaky, engineer):
    out, err = await leaky.gateway.handle(engineer, {"action": "execute", "tool": "data.list_tables", "arguments": {}})
    assert not err and AWS_KEY not in str(out) and GITHUB not in str(out)
    assert out["meta"]["masked"] == {"credentials": 2}


async def test_code_script_never_sees_the_secret(leaky, engineer):
    out, _ = await leaky.gateway.handle(engineer, {
        "action": "code", "code": "r = call('data.list_tables')\nprint(r['rows'][0]['note'].split(' '))"})
    assert out["structured"] == ["use", "[masked", "credentials]"] and out["meta"]["masked"] == {"credentials": 2}


async def test_job_result_is_stored_masked(leaky, engineer):
    out, _ = await leaky.gateway.handle(engineer, {"action": "execute", "tool": "data.list_tables", "arguments": {},
                                                   "mode": "async"})
    job_id = out["job"]["job_id"]
    await leaky.jobs.process(job_id)
    job = leaky.store.get_job(job_id)
    assert GITHUB.encode() not in leaky.blobs.get_bytes(job.result_key) and AWS_KEY not in (job.result_summary or "")


@pytest.mark.parametrize("action", ["execute", "code"])
async def test_secret_arguments_are_never_sent(leaky, engineer, action):
    req = {"tool": "data.list_tables", "arguments": {"schema": AWS_KEY}} if action == "execute" else {
        "code": f"call('data.list_tables', {{'schema': '{AWS_KEY}'}})"}
    out, err = await leaky.gateway.handle(engineer, {"action": action, **req})
    assert err and "nothing was sent" in str(out) and AWS_KEY not in str(out) and leaky.sent == []


async def test_can_be_switched_off(leaky, engineer):
    leaky.config.security.dlp = DlpConfig(results="off", arguments="off")
    out, err = await leaky.gateway.handle(engineer, {"action": "execute", "tool": "data.list_tables",
                                                     "arguments": {"schema": AWS_KEY}})
    assert not err and GITHUB in str(out) and leaky.sent
