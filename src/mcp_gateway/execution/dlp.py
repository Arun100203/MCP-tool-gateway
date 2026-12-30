"""Data-leak scanning of what tools return and of what is sent to them.

Results are masked before the model, a `code` script or stored job results see them. Arguments that contain such a
value are refused, so a prompt injection cannot use one server's tool to pass on a secret read elsewhere.

This is pattern matching: it catches accidents and known formats, not somebody who deliberately encodes a value.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from typing import Any

from mcp_gateway.config import DlpConfig
from mcp_gateway.errors import InvalidArgumentsError
from mcp_gateway.models import NormalizedResult

MAX_DEPTH = 60
_NAMES = (
    r"(?:password|passwd|secret|client_?secret|secret_?access_?key|secret_?key|api_?key|access_?token|auth_?token|"
    r"refresh_?token|private_?key)")
_SECRET_FIELD = re.compile(rf"(?:[a-z0-9]{{1,20}}[_-]){{0,4}}{_NAMES}", re.I)
_REFERENCE = re.compile(r"(?:ssm:|env:|arn:|\$|\{|<|\*{3}|\[masked)")  # points at a secret, or is already masked


def _luhn(m: re.Match[str]) -> bool:
    digits = [int(c) for c in m.group() if c.isdigit()]
    odd, even = digits[-1::-2], digits[-2::-2]
    return (sum(odd) + sum(sum(divmod(2 * d, 10)) for d in even)) % 10 == 0


def _looks_random(m: re.Match[str]) -> bool:
    """`password = getpass()` in source code is not a secret; `password=hunter2abc` is."""
    v = m.group("v")
    return any(c.isdigit() for c in v) and any(c.isalpha() for c in v) and not _REFERENCE.match(v)


Check = Callable[[re.Match[str]], bool]
# kind -> [(pattern, extra check)]. A group named `v` limits the mask to that part. Every repeat is bounded.
_PATTERNS: dict[str, list[tuple[re.Pattern[str], Check | None]]] = {
    "credentials": [(re.compile(p, f), c) for p, f, c in (
        (r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----(?:(?!-----END).){0,8000}(?:-----END[A-Z ]{0,40}-----)?", re.S, None),
        (r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", 0, None),
        (r"\bmgw_[A-Za-z0-9]{6,40}_[A-Za-z0-9_-]{16,200}", 0, None),
        (r"\bsk-(?:ant|proj)-[A-Za-z0-9_-]{16,300}", 0, None),
        (r"\b(?:gh[pousr]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{20,255})", 0, None),
        (r"\bATATT[A-Za-z0-9_=-]{16,500}", 0, None),
        (r"\b(?:ya29\.[A-Za-z0-9._-]{16,2000}|GOCSPX-[A-Za-z0-9_-]{16,100}|AIza[A-Za-z0-9_-]{35})", 0, None),
        (r"\b(?:PMAK-[A-Za-z0-9-]{16,200}|lin_api_[A-Za-z0-9]{16,200}|sntry[a-z]_[A-Za-z0-9+/=_-]{16,500})", 0, None),
        (r"\b(?:xox[abeprs]-[A-Za-z0-9-]{10,300}|[rs]k_live_[A-Za-z0-9]{16,200})", 0, None),
        (r"\beyJ[A-Za-z0-9_-]{8,4000}\.eyJ[A-Za-z0-9_-]{8,8000}\.[A-Za-z0-9_-]{10,2000}", 0, None),  # signed JWT
        (r"\b(?:bearer|basic)\s{1,3}(?P<v>[A-Za-z0-9._~+/=-]{20,2000})", re.I, _looks_random),
        (r"://[^\s/:@\"']{1,100}:(?P<v>[^\s/@\"']{3,200})@", 0, None),  # password inside a URL
        (rf"{_NAMES}[\"']?\s{{0,3}}[=:]\s{{0,3}}[\"']?(?P<v>[^\s\"',;()<>\[\]{{}}]{{8,300}})", re.I,
         _looks_random),
    )],
    "payment_card": [(re.compile(
        r"(?<![\w.-])(?:4\d{3}|5[1-5]\d{2}|2[2-7]\d{2}|6011|65\d{2})([ -]?)\d{4}\1\d{4}\1\d{4}(?![\w-])"
        r"|(?<![\w.-])3[47]\d{2}([ -]?)\d{6}\2\d{5}(?![\w-])"), _luhn)],
    "us_ssn": [(re.compile(r"(?<![\w-])(?!000|666|9)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\w-])"), None)],
    "email": [(re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,5}"), None)],
}


def mask_text(text: str, kinds: list[str], found: Counter[str]) -> str:
    for kind in kinds:
        for pattern, check in _PATTERNS[kind]:
            def replace(m: re.Match[str], kind: str = kind, check: Check | None = check) -> str:
                if check is not None and not check(m):
                    return m.group()
                found[kind] += 1
                mask = f"[masked {kind}]"
                if "v" not in m.re.groupindex:
                    return mask
                start, end = m.start("v") - m.start(), m.end("v") - m.start()
                return m.group()[:start] + mask + m.group()[end:]
            text = pattern.sub(replace, text)
    return text


def mask_value(value: Any, kinds: list[str], found: Counter[str], depth: int = 0) -> Any:
    if isinstance(value, str):
        return mask_text(value, kinds, found)
    if not isinstance(value, dict | list | tuple):
        return value
    if depth > MAX_DEPTH:
        return "[nested too deeply to scan]"
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if ("credentials" in kinds and isinstance(v, str) and len(v) >= 6 and _SECRET_FIELD.fullmatch(str(k))
                    and not _REFERENCE.match(v)):
                found["credentials"] += 1
                out[k] = "[masked credentials]"
            else:
                out[k] = mask_value(v, kinds, found, depth + 1)
        return out
    return [mask_value(v, kinds, found, depth + 1) for v in value]


def protect_result(res: NormalizedResult, cfg: DlpConfig) -> NormalizedResult:
    """Mask a tool's result. `meta.masked` tells the model that something was removed, and how much."""
    if cfg.results == "off":
        return res
    kinds, found = list(cfg.detect), Counter[str]()
    res.structured = mask_value(res.structured, kinds, found)
    res.content = mask_value(res.content, kinds, found)
    if res.error:
        res.error.message = mask_text(res.error.message, kinds, found)
    if found:
        res.meta["masked"] = dict(found)
    return res


def check_arguments(tool_id: str, args: Any, cfg: DlpConfig) -> None:
    if cfg.arguments == "off":
        return
    found = Counter[str]()
    # Emails are ordinary arguments ("events of a@b.c"), so they are only ever masked in results.
    mask_value(args, [k for k in cfg.detect if k != "email"], found)
    if found:
        raise InvalidArgumentsError(
            f"arguments for '{tool_id}' contain what looks like {', '.join(sorted(found))}; nothing was sent. "
            "Remove the value and retry.", code="sensitive_arguments")
