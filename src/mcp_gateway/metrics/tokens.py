"""Token counting.

- AnthropicTokenCounter uses the Messages `count_tokens` endpoint: exact for Claude. It is called only at sync time
  (tool definitions change rarely) and results are cached by content hash, so it adds no per-request latency.
- EstimateTokenCounter is a fast offline heuristic (about +/-15% on JSON-heavy text) used when no API access exists.
  Do not use tiktoken for Claude: it is a different tokenizer and undercounts.
"""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from typing import Any, Protocol

from mcp_gateway.logging import get_logger, log_event

log = get_logger(__name__)
_SAFE = re.compile(r"[^a-zA-Z0-9_-]")


def llm_tool_name(tool_id: str) -> str:
    """Claude tool names must match ^[a-zA-Z0-9_-]{1,64}$; gateway ids use '<server>.<tool>'."""
    return _SAFE.sub("_", tool_id.replace(".", "__"))[:64]


def tool_definition(tool_id: str, description: str, input_schema: dict[str, Any]) -> dict[str, Any]:
    """How a tool would be exposed directly to Claude (the 'direct exposure' baseline)."""
    return {"name": llm_tool_name(tool_id), "description": description, "input_schema": input_schema}


class TokenCounter(Protocol):
    def count_text(self, text: str) -> int: ...
    def count_tool(self, definition: dict[str, Any]) -> int: ...


class EstimateTokenCounter:
    """Heuristic: ~3.6 chars/token for prose, ~3.0 for JSON/code."""

    def count_text(self, text: str) -> int:
        if not text:
            return 0
        symbols = sum(1 for c in text if c in '{}[]":,_')
        ratio = 3.0 if symbols / max(1, len(text)) > 0.08 else 3.6
        return max(1, round(len(text) / ratio))

    def count_tool(self, definition: dict[str, Any]) -> int:
        return self.count_text(json.dumps(definition, separators=(",", ":"))) + 6


class AnthropicTokenCounter:
    """Exact counts from the Anthropic count_tokens endpoint, with an estimate fallback on any error."""

    def __init__(self, model: str) -> None:
        import anthropic

        self.client = anthropic.Anthropic()
        self.model = model
        self.fallback = EstimateTokenCounter()
        self._base: int | None = None
        self._tool_overhead: int | None = None

    def _count(self, **kw: Any) -> int:
        resp = self.client.messages.count_tokens(model=self.model,
                                                 messages=[{"role": "user", "content": "hi"}], **kw)
        return int(resp.input_tokens)

    def _baselines(self) -> tuple[int, int]:
        if self._base is None or self._tool_overhead is None:
            self._base = self._count()
            tiny = {"name": "t", "description": "t", "input_schema": {"type": "object", "properties": {}}}
            # Fixed cost the API adds once when any tool is present (tool-use system prompt), minus the tiny tool.
            self._tool_overhead = max(0, self._count(tools=[tiny]) - self._base - 8)
        return self._base, self._tool_overhead

    def count_text(self, text: str) -> int:
        if not text:
            return 0
        try:
            return _cached(self, "t", text, lambda: self._count_text_uncached(text))
        except Exception as e:  # noqa: BLE001
            log_event(log, "count_tokens failed; using estimate", error=str(e))
            return self.fallback.count_text(text)

    def _count_text_uncached(self, text: str) -> int:
        base, _ = self._baselines()
        resp = self.client.messages.count_tokens(model=self.model, messages=[{"role": "user", "content": text}])
        return max(0, int(resp.input_tokens) - base + 1)

    def count_tool(self, definition: dict[str, Any]) -> int:
        key = json.dumps(definition, sort_keys=True)
        try:
            return _cached(self, "d", key, lambda: self._count_tool_uncached(definition))
        except Exception as e:  # noqa: BLE001
            log_event(log, "count_tokens failed; using estimate", error=str(e))
            return self.fallback.count_tool(definition)

    def _count_tool_uncached(self, definition: dict[str, Any]) -> int:
        base, overhead = self._baselines()
        return max(1, self._count(tools=[definition]) - base - overhead)


_CACHE: dict[str, int] = {}


def _cached(counter: Any, kind: str, text: str, fn: Any) -> int:
    key = f"{id(counter)}:{kind}:{hashlib.sha256(text.encode()).hexdigest()}"
    if key not in _CACHE:
        if len(_CACHE) > 50_000:
            _CACHE.clear()
        _CACHE[key] = fn()
    return _CACHE[key]


@lru_cache(maxsize=4)
def build_token_counter(kind: str, model: str) -> TokenCounter:
    if kind == "anthropic":
        try:
            return AnthropicTokenCounter(model)
        except Exception as e:  # noqa: BLE001 - missing SDK or credentials
            log_event(log, "anthropic token counter unavailable; using estimate", error=str(e))
    return EstimateTokenCounter()
