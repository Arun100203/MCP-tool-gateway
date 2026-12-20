"""Normalize upstream results into one envelope and trim them to a token budget.

Different MCP servers return text, JSON-in-text, structured content, images and embedded resources. The agent always
gets the same shape: {ok, tool, structured?, content?, error?, meta}. Oversized results are trimmed (JSON-aware where
possible) so a single noisy tool cannot flood the agent's context; the full result is kept for async jobs in S3.
"""

from __future__ import annotations

import json
from typing import Any

import mcp_types as types

from mcp_gateway.metrics.tokens import TokenCounter
from mcp_gateway.models import ErrorInfo, NormalizedResult


def _block(c: Any) -> dict[str, Any]:
    if isinstance(c, types.TextContent):
        text = c.text
        stripped = text.strip()
        if stripped[:1] in "{[":
            try:
                return {"type": "json", "data": json.loads(stripped)}
            except ValueError:
                pass
        return {"type": "text", "text": text}
    if isinstance(c, types.ImageContent):
        return {"type": "image", "mime": c.mime_type, "bytes_b64": len(c.data), "note": "image omitted"}
    if isinstance(c, types.AudioContent):
        return {"type": "audio", "mime": c.mime_type, "note": "audio omitted"}
    if isinstance(c, types.ResourceLink):
        return {"type": "resource_link", "uri": str(c.uri), "name": c.name}
    if isinstance(c, types.EmbeddedResource):
        res = c.resource
        if isinstance(res, types.TextResourceContents):
            return {"type": "resource", "uri": str(res.uri), "text": res.text}
        return {"type": "resource", "uri": str(res.uri), "note": "binary resource omitted"}
    dumped = c.model_dump(mode="json", exclude_none=True) if hasattr(c, "model_dump") else {"value": str(c)}
    return {"type": dumped.get("type", "unknown"), "data": dumped}


def normalize(tool_id: str, result: types.CallToolResult) -> NormalizedResult:
    blocks = [_block(c) for c in (result.content or [])]
    structured = result.structured_content
    # Drop a text/json block that only repeats the structured content (common in MCP servers): saves tokens.
    if structured is not None:
        blocks = [b for b in blocks if not (b["type"] == "json" and b.get("data") == structured)]
    if result.is_error:
        msg = " ".join(b.get("text", "") or json.dumps(b.get("data", ""))[:500] for b in blocks)[:1000] or \
            "upstream tool reported an error"
        return NormalizedResult(ok=False, tool=tool_id, content=[], structured=structured,
                                error=ErrorInfo(code="tool_error", message=msg, retryable=False))
    return NormalizedResult(ok=True, tool=tool_id, content=blocks, structured=structured)


def _dump(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), default=str)


def _shrink(value: Any, budget_chars: int) -> Any:
    """JSON-aware trimming: long lists keep a head plus a count, long strings are cut."""
    if isinstance(value, str):
        return value if len(value) <= budget_chars else value[: max(40, budget_chars - 20)] + "…[truncated]"
    if isinstance(value, list):
        if len(_dump(value)) <= budget_chars:
            return value
        out, used = [], 2
        for item in value:
            piece = _shrink(item, max(80, budget_chars // 4))
            size = len(_dump(piece)) + 1
            if used + size > budget_chars and out:
                break
            out.append(piece)
            used += size
        if len(out) < len(value):
            out.append({"_truncated": f"{len(value) - len(out)} more items"})
        return out
    if isinstance(value, dict):
        if len(_dump(value)) <= budget_chars:
            return value
        # Small fields are kept whole; the remaining budget is shared by the large ones in proportion to size.
        sizes = {k: len(_dump(v)) + len(k) + 4 for k, v in value.items()}
        fair = budget_chars / max(1, len(value))
        small = {k for k, n in sizes.items() if n <= fair}
        left = max(60 * max(1, len(value) - len(small)), budget_chars - sum(sizes[k] for k in small))
        big_total = sum(n for k, n in sizes.items() if k not in small) or 1
        return {k: (v if k in small else _shrink(v, max(60, int(left * sizes[k] / big_total))))
                for k, v in value.items()}
    return value


def fit_to_budget(res: NormalizedResult, counter: TokenCounter, budget_tokens: int) -> tuple[NormalizedResult, int]:
    """Return (trimmed result, original token count)."""
    original = counter.count_text(_dump(res.to_agent()))
    if original <= budget_tokens:
        res.meta["tokens"] = original
        return res, original
    chars_per_token = max(2.5, len(_dump(res.to_agent())) / max(1, original))
    budget_chars = int(budget_tokens * chars_per_token * 0.9)
    trimmed = res.model_copy(deep=True)
    if trimmed.structured is not None:
        trimmed.structured = _shrink(trimmed.structured, budget_chars // 2 if trimmed.content else budget_chars)
    if trimmed.content:
        per = max(200, budget_chars // (2 if trimmed.structured is not None else 1) // len(trimmed.content))
        trimmed.content = [_shrink(b, per) for b in trimmed.content]
    trimmed.meta["truncated"] = True
    trimmed.meta["original_tokens"] = original
    trimmed.meta["tokens"] = counter.count_text(_dump(trimmed.to_agent()))
    return trimmed, original
