"""Query planning for multi-intent requests.

The default planner is rule-based and free: "find the failing build and then post it to slack" becomes two searches
whose results are interleaved, so each intent gets its best tools. An LLM planner would cost tokens on every search,
which works against the purpose of the gateway, so it is not used on the request path.
"""

from __future__ import annotations

import re

_SPLIT = re.compile(
    r"\s*(?:;|\band then\b|\bthen\b|\bafter that\b|\bafterwards\b|\balso\b|\bas well as\b|\band\s+(?=(?:"
    r"create|open|send|post|notify|email|merge|delete|update|run|start|deploy|close|assign|export|schedule|share|"
    r"upload|download|list|get|find|search|check)\b))\s*",
    re.I,
)
_MIN_WORDS = 2


def split_query(query: str, max_parts: int = 4) -> list[str]:
    parts = [p.strip(" ,.") for p in _SPLIT.split(query) if p and p.strip(" ,.")]
    parts = [p for p in parts if len(p.split()) >= _MIN_WORDS]
    if len(parts) <= 1:
        return [query.strip()]
    return parts[:max_parts]
