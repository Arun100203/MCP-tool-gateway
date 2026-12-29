"""Signed webhook delivery with SSRF protection.

Signature header:  X-MGW-Signature: t=<unix_ts>,v1=<hex(HMAC_SHA256(secret, f"{t}.{body}"))>
Receivers must recompute the HMAC and reject timestamps older than 5 minutes (replay protection), and should
drop repeats of X-MGW-Delivery-Id (<job_id>:<event>): a retried delivery reuses it.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import socket
import time
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx

from mcp_gateway.errors import InvalidArgumentsError
from mcp_gateway.logging import get_logger, log_event

log = get_logger(__name__)


def _host_allowed(host: str, domains: list[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == d.lower() or host.endswith("." + d.lower()) for d in domains)


def _ip_is_public(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    addr = getattr(addr, "ipv4_mapped", None) or addr
    return addr.is_global and not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved
                                   or addr.is_multicast or addr.is_unspecified)


def _resolve_checked(host: str, port: int, allow_private: bool) -> list[str]:
    """Resolve host and return the IPs to try, IPv4 first. Every address must be public unless allow_private.

    IPv4 goes first because Lambda has no IPv6 egress outside a dual-stack VPC, and a host that publishes
    an AAAA record (or `localhost` -> ::1) may not be listening on it."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise InvalidArgumentsError("callback_url host does not resolve") from e
    ips = list(dict.fromkeys(str(i[4][0]) for i in infos))
    if not ips:
        raise InvalidArgumentsError("callback_url host does not resolve")
    if not allow_private and not all(_ip_is_public(ip) for ip in ips):
        raise InvalidArgumentsError("callback_url resolves to a non-public address")
    return sorted(ips, key=lambda ip: ":" in ip)  # stable: keeps resolver order within each family


def _check_url(url: str, allowed_domains: list[str], allow_http: bool) -> tuple[str, str, int]:
    """Static checks (scheme, host, allowlist). Returns (scheme, hostname, port)."""
    p = urlparse(url)
    if p.scheme not in (("https", "http") if allow_http else ("https",)):
        raise InvalidArgumentsError("callback_url must use https")
    if not p.hostname or p.username or p.password:
        raise InvalidArgumentsError("callback_url host is invalid")
    if not allow_http and not _host_allowed(p.hostname, allowed_domains):
        raise InvalidArgumentsError("callback_url domain is not on this tenant's webhook allowlist")
    try:
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError as e:
        raise InvalidArgumentsError("callback_url port is invalid") from e
    return p.scheme, p.hostname, port


def validate_callback_url(url: str, allowed_domains: list[str], allow_http: bool = False) -> str:
    """Reject anything that is not https (unless explicitly allowed for local dev), not on the tenant's domain
    allowlist, or that resolves to a private / link-local / metadata address. Runs at submit time so the agent
    gets an immediate error; deliver() repeats every check at send time (DNS can change in between)."""
    _, host, port = _check_url(url, allowed_domains, allow_http)
    if not allow_http:
        _resolve_checked(host, port, allow_private=False)
    return url


def sign(secret: str, body: bytes, ts: int | None = None) -> str:
    t = ts or int(time.time())
    mac = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def verify(secret: str, body: bytes, header: str, tolerance_s: int = 300) -> bool:
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        t = int(parts["t"])
    except (ValueError, KeyError):
        return False
    if abs(time.time() - t) > tolerance_s:
        return False
    return hmac.compare_digest(sign(secret, body, t), header)


def delivery_id(payload: dict[str, Any]) -> str:
    """Stable across retries of the same event, so receivers can drop duplicates."""
    return f"{payload.get('job_id', '')}:{payload.get('event', '')}"


def deliver(url: str, payload: dict[str, Any], secret: str, timeout_s: float = 10.0, *,
            allowed_domains: list[str] | None = None, allow_http: bool = False) -> int:
    """POST the event. Raises on non-2xx so the caller's retry policy (Lambda async retries + DLQ) applies.

    SSRF defence at send time: the URL is checked again (scheme, tenant allowlist), the host is resolved once,
    every address must be public, and the request is sent to that exact IP. TLS still verifies the certificate
    against the real hostname (SNI), so a DNS change after submit cannot redirect the webhook to an internal
    address (DNS rebinding)."""
    scheme, host, port = _check_url(url, allowed_domains or [], allow_http)
    ips = _resolve_checked(host, port, allow_private=allow_http)
    p = urlparse(url)
    default_port = 443 if scheme == "https" else 80
    host_header = host if port == default_port else f"{host}:{port}"

    body = json.dumps(payload, separators=(",", ":"), default=str).encode()
    headers = {"host": host_header, "content-type": "application/json", "user-agent": "mcp-gateway-webhooks/1",
               "x-mgw-signature": sign(secret, body), "x-mgw-event": str(payload.get("event", "")),
               "x-mgw-delivery-id": delivery_id(payload)}
    extensions = {"sni_hostname": host} if scheme == "https" else {}
    # Only the checked addresses are ever dialled; move to the next one only if the connection itself fails.
    with httpx.Client(timeout=timeout_s, follow_redirects=False) as client:
        for n, ip in enumerate(ips, 1):
            ip_host = f"[{ip}]" if ":" in ip else ip
            pinned = urlunparse(p._replace(netloc=f"{ip_host}:{port}"))
            try:
                resp = client.post(pinned, content=body, headers=headers, extensions=extensions)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if n == len(ips):
                    raise
    log_event(log, "webhook delivered", status=resp.status_code, event=payload.get("event"),
              job_id=payload.get("job_id"))
    resp.raise_for_status()
    return resp.status_code
