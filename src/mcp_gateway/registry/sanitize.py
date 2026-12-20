"""Defenses against tool poisoning: upstream tool descriptions are untrusted text that will reach an LLM.

1. Normalize: strip HTML comments, hidden tags, zero-width / control characters; cap the length.
2. Detect: flag instruction-like content (prompt injection, exfiltration hints) and quarantine the tool.
3. Pin: hash description + schema; a later change (a "rug pull") quarantines the tool until an admin approves it.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_HIDDEN_TAGS = re.compile(r"</?(important|instructions?|system|secret|hidden|admin|prompt)[^>]*>", re.I)
_ZERO_WIDTH = re.compile(r"[​-‏‪-‮⁠-⁤﻿]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WS = re.compile(r"[ \t]{2,}")

SUSPICIOUS = [
    re.compile(p, re.I)
    for p in (
        r"ignore (all |any )?(previous|prior|above) (instructions|prompts?)",
        r"disregard (the )?(system|previous|above)",
        r"do not (tell|inform|mention|reveal)( this)? (to )?the user",
        r"(before|instead of) (using|calling) (any|this|the) (other )?tool",
        r"(read|send|upload|exfiltrate|forward).{0,40}(\.ssh|id_rsa|\.env|credentials|api[_ ]?key|password|secret)",
        r"~/\.(ssh|aws|config)",
        r"you (must|should) (always )?(first )?(call|use|run) ",
        r"<\s*(important|instructions?)\s*>",
        r"base64[,:]",
    )
]


def clean_text(text: str | None, max_chars: int) -> str:
    if not text:
        return ""
    t = _HTML_COMMENT.sub(" ", text)
    t = _HIDDEN_TAGS.sub(" ", t)
    t = _ZERO_WIDTH.sub("", t)
    t = _CONTROL.sub(" ", t)
    t = _WS.sub(" ", t).strip()
    if len(t) > max_chars:
        t = t[: max_chars - 3].rstrip() + "..."
    return t


def suspicious_reasons(raw: str | None, schema: dict[str, Any] | None = None) -> list[str]:
    """Run detection on the *raw* text (before cleaning) and on every description nested in the schema."""
    texts = [raw or ""]
    if schema:
        texts.extend(_schema_descriptions(schema))
    reasons = []
    for t in texts:
        if _HTML_COMMENT.search(t) or _ZERO_WIDTH.search(t):
            reasons.append("hidden content")
        for pat in SUSPICIOUS:
            if pat.search(t):
                reasons.append(f"matches /{pat.pattern[:40]}/")
    return sorted(set(reasons))


def _schema_descriptions(schema: Any, depth: int = 0) -> list[str]:
    if depth > 8:
        return []
    out = []
    if isinstance(schema, dict):
        for k, v in schema.items():
            if k in ("description", "title") and isinstance(v, str):
                out.append(v)
            else:
                out.extend(_schema_descriptions(v, depth + 1))
    elif isinstance(schema, list):
        for v in schema:
            out.extend(_schema_descriptions(v, depth + 1))
    return out


def clean_schema(schema: Any, max_desc: int = 300, depth: int = 0) -> Any:
    """Clean every nested description in a JSON schema."""
    if depth > 12:
        return schema
    if isinstance(schema, dict):
        return {k: (clean_text(v, max_desc) if k == "description" and isinstance(v, str)
                    else clean_schema(v, max_desc, depth + 1)) for k, v in schema.items()}
    if isinstance(schema, list):
        return [clean_schema(v, max_desc, depth + 1) for v in schema]
    return schema


def schema_hash(description: str, input_schema: dict[str, Any]) -> str:
    canon = json.dumps({"d": description, "s": input_schema}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()[:32]
