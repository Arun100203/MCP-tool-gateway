"""Sign requests to an AWS-hosted MCP server (SigV4) as one IAM role that can only read.

The role is what makes such a server safe: its tools can call any AWS API, so what they may do is decided by IAM and
not by the text of the request. Each caller gets their own session name, so CloudTrail shows who asked.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from collections.abc import AsyncGenerator, Generator
from typing import Any

import anyio.to_thread
import httpx2
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.exceptions import BotoCoreError, ClientError

from mcp_gateway.config import AwsAuthConfig
from mcp_gateway.errors import UpstreamError
from mcp_gateway.logging import get_logger, log_event

log = get_logger(__name__)
SESSION_S = 900  # the shortest AWS allows
RENEW_BEFORE_S = 120
MAX_CACHED = 200


def session_name(user: Any | None) -> str:
    """A CloudTrail-safe name. The hash keeps two people apart when cleaning or cutting makes their names equal."""
    if user is None:
        return "mcp-gateway-sync"
    digest = hashlib.sha256(f"{user.tenant}/{user.subject}".encode()).hexdigest()[:8]
    return f"mcp-{re.sub(r'[^A-Za-z0-9_-]', '-', user.subject)[:48]}-{digest}"


class RoleSessions:
    """Short-lived credentials of a role, cached per caller."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], tuple[Credentials, float]] = {}
        self._lock = threading.Lock()
        self._sts: Any = None

    def get(self, role_arn: str, region: str, name: str) -> Credentials:
        if not role_arn:
            raise UpstreamError("the read-only AWS role is not configured on this gateway", retryable=False)
        key = (role_arn, name)
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[1] - RENEW_BEFORE_S > time.time():
                return hit[0]
            if self._sts is None:
                import boto3

                self._sts = boto3.client("sts", region_name=region)
            try:
                c = self._sts.assume_role(RoleArn=role_arn, RoleSessionName=name,
                                          DurationSeconds=SESSION_S)["Credentials"]
            except (BotoCoreError, ClientError) as e:  # its text names the account and role, so only log it
                log_event(log, "assume_role failed", error=repr(e)[:300])
                raise UpstreamError("the gateway could not switch to its read-only AWS role") from None
            creds = Credentials(c["AccessKeyId"], c["SecretAccessKey"], c["SessionToken"])
            if len(self._cache) >= MAX_CACHED:
                self._cache.clear()
            self._cache[key] = (creds, c["Expiration"].timestamp())
            return creds


class SigV4(httpx2.Auth):
    requires_request_body = True

    def __init__(self, sessions: RoleSessions, cfg: AwsAuthConfig, role_arn: str, name: str) -> None:
        self.sessions, self.cfg, self.role_arn, self.name = sessions, cfg, role_arn, name

    def _sign(self, request: httpx2.Request) -> None:
        creds = self.sessions.get(self.role_arn, self.cfg.region, self.name)
        headers = {"host": request.headers["host"]}
        if "content-type" in request.headers:
            headers["content-type"] = request.headers["content-type"]
        signed = AWSRequest(method=request.method, url=str(request.url), data=request.content, headers=headers)
        SigV4Auth(creds, self.cfg.service, self.cfg.region).add_auth(signed)
        for k, v in signed.headers.items():
            request.headers[k] = v

    def sync_auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response, None]:
        request.read()
        self._sign(request)
        yield request

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        await request.aread()
        await anyio.to_thread.run_sync(self._sign, request)  # the first call of a session waits for STS
        yield request
