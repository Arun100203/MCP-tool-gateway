"""Servers reached with an IAM role (SigV4) and servers whose address is kept out of the configuration."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx2
import mcp_types as types
import pytest
from pydantic import ValidationError

from mcp_gateway.auth.connections import User
from mcp_gateway.config import AwsAuthConfig, GatewayConfig, UpstreamServerConfig, load_gateway_config
from mcp_gateway.errors import UpstreamError
from mcp_gateway.registry.sync import marked_read_only
from mcp_gateway.upstream.aws_auth import RoleSessions, SigV4, session_name
from mcp_gateway.upstream.manager import UpstreamManager

ROLE = "arn:aws:iam::123456789012:role/read"


class FakeSts:
    def __init__(self, minutes: float = 15) -> None:
        self.calls: list[dict] = []
        self.minutes = minutes

    def assume_role(self, **kw):
        self.calls.append(kw)
        return {"Credentials": {"AccessKeyId": "AK", "SecretAccessKey": "SK", "SessionToken": f"T{len(self.calls)}",
                                "Expiration": datetime.now(UTC) + timedelta(minutes=self.minutes)}}


def sessions(minutes: float = 15) -> RoleSessions:
    s = RoleSessions()
    s._sts = FakeSts(minutes)
    return s


def test_sessions_are_per_person_and_renewed():
    s = sessions()
    a, b = session_name(User("t", "ann")), session_name(User("t", "bob"))
    s.get(ROLE, "us-east-1", a), s.get(ROLE, "us-east-1", a), s.get(ROLE, "us-east-1", b)
    assert [c["RoleSessionName"] for c in s._sts.calls] == [a, b]
    old = sessions(minutes=1)  # about to expire
    old.get(ROLE, "us-east-1", a), old.get(ROLE, "us-east-1", a)
    assert len(old._sts.calls) == 2


def test_session_names_are_valid_and_distinct():
    long = [session_name(User("t", "x" * 100 + c)) for c in "ab"]
    assert long[0] != long[1] and all(len(n) <= 64 for n in long)
    assert session_name(User("t", "a b/c")).startswith("mcp-a-b-c-")


async def test_requests_are_signed():
    seen = []

    def server(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200)

    auth = SigV4(sessions(), AwsAuthConfig(role=ROLE), ROLE, "mcp-x")
    async with httpx2.AsyncClient(auth=auth, transport=httpx2.MockTransport(server)) as c:
        await c.post("https://aws-mcp.us-east-1.api.aws/mcp", json={"a": 1})
    h = seen[0].headers
    assert "/us-east-1/aws-mcp/aws4_request" in h["authorization"] and h["x-amz-security-token"] == "T1"


def test_missing_role_is_a_clear_error():
    with pytest.raises(UpstreamError, match="not configured"):
        sessions().get("", "us-east-1", "x")


def test_a_failed_role_switch_does_not_leak_the_account():
    from botocore.exceptions import ClientError

    class Denied:
        def assume_role(self, **kw):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": f"not allowed on {ROLE}"}}, "AssumeRole")

    s = RoleSessions()
    s._sts = Denied()
    with pytest.raises(UpstreamError) as e:
        s.get(ROLE, "us-east-1", "x")
    assert "123456789012" not in str(e.value)


def test_only_listed_tools_become_read_only():
    up = load_gateway_config("config/gateway.aws.yaml").upstream("aws")
    risky = types.ToolAnnotations(read_only_hint=False, destructive_hint=True)
    script, url = (types.Tool(name=n, input_schema={"type": "object"}, annotations=risky)
                   for n in ("aws___run_script", "aws___get_presigned_url"))
    assert marked_read_only(script, up) and not marked_read_only(url, up)
    assert not marked_read_only(script, None)
    assert not marked_read_only(script, up.model_copy(update={"aws_auth": None}))


def test_config_rules():
    base = {"name": "x", "transport": "http", "aws_auth": {"role": ROLE}}
    UpstreamServerConfig(**base, url="https://a.example/mcp")
    for bad in ({"url": "http://a.example/mcp"}, {"url": "https://a.example", "user_auth": {}}):
        with pytest.raises(ValidationError):
            UpstreamServerConfig(**{**base, **bad})


@pytest.mark.parametrize("value", ["", "http://jenkins.example/mcp", "ftp://x"])
def test_referenced_address_must_be_https(monkeypatch, value):
    monkeypatch.setenv("JENKINS_URL", value)
    up = UpstreamServerConfig(name="jenkins", transport="http", url="env:JENKINS_URL", user_auth={})
    m = UpstreamManager(GatewayConfig(upstreams=[up]))
    with pytest.raises(UpstreamError) as e:
        m._url(up)
    assert "jenkins.example" not in str(e.value)
    monkeypatch.setenv("JENKINS_URL", "https://jenkins.example/mcp")
    assert m._url(up) == "https://jenkins.example/mcp"


def test_saved_token_is_bound_to_the_real_host(container, monkeypatch):
    up = UpstreamServerConfig(name="jenkins", transport="http", url="env:JENKINS_URL", user_auth={})
    monkeypatch.setenv("JENKINS_URL", "https://a.example/mcp")
    first = container.connections._context(up, User("t", "ann"))
    monkeypatch.setenv("JENKINS_URL", "https://b.example/mcp")
    assert container.connections._context(up, User("t", "ann")) != first
