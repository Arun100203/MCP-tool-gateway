"""GatewayService: the logic behind the single `tool_gateway` MCP tool.

    search   -> permission-filtered hybrid semantic search over the registry, returns compact tool cards
    describe -> compact input schemas for 1-3 chosen tools
    execute  -> validate, route sync or async, call the upstream through one gateway, normalize, trim
    code     -> run a small sandboxed script that calls read-only tools; only what it prints is returned
    job      -> status | result | cancel for long-running tools
"""

from __future__ import annotations

import json
import time
from typing import Any

from mcp_gateway.auth import Policy, RateLimiter
from mcp_gateway.auth.connections import User
from mcp_gateway.config import GatewayConfig, Settings
from mcp_gateway.errors import (
    ConfirmationRequiredError,
    ForbiddenError,
    GatewayError,
    InvalidArgumentsError,
    NotFoundError,
    QuarantinedError,
    UpstreamTimeoutError,
)
from mcp_gateway.execution import fit_to_budget, normalize, validate_arguments
from mcp_gateway.execution.code import run_code
from mcp_gateway.execution.dlp import check_arguments, protect_result
from mcp_gateway.jobs.service import JobService, expected_duration
from mcp_gateway.logging import audit
from mcp_gateway.metrics.savings import SavingsMeter
from mcp_gateway.metrics.tokens import TokenCounter
from mcp_gateway.models import NormalizedResult, Principal, ToolRecord
from mcp_gateway.orchestration.planner import split_query
from mcp_gateway.registry.sync import describe_payload
from mcp_gateway.search.retriever import IndexManager
from mcp_gateway.storage.base import Store
from mcp_gateway.upstream.manager import UpstreamManager

LAST_SEARCH_TTL_S = 900
RECENT_SEARCHES = 3


def _dump(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), default=str)


class GatewayService:
    def __init__(self, settings: Settings, config: GatewayConfig, store: Store, index: IndexManager,
                 upstreams: UpstreamManager, jobs: JobService, counter: TokenCounter, meter: SavingsMeter,
                 policy: Policy, limiter: RateLimiter) -> None:
        self.s = settings
        self.config = config
        self.store = store
        self.index = index
        self.upstreams = upstreams
        self.jobs = jobs
        self.counter = counter
        self.meter = meter
        self.policy = policy
        self.limiter = limiter
        self.gateway_def_tokens = 0  # set by the server once the tool definition is known
        self._tools_cache: tuple[float, dict[str, ToolRecord]] = (0.0, {})
        self._baseline_cache: dict[str, tuple[float, int, set[str]]] = {}

    # ------------------------------------------------------------------------------------------ registry views
    def tools(self) -> dict[str, ToolRecord]:
        ts, cached = self._tools_cache
        if time.time() - ts > self.s.index_refresh_s or not cached:
            cached = {t.id: t for t in self.store.list_tools()}
            self._tools_cache = (time.time(), cached)
            self._baseline_cache.clear()
        return cached

    def visible(self, p: Principal) -> tuple[set[str], int]:
        """(tool ids the principal may use, tokens those tools would cost if exposed directly)."""
        key = self.policy.policy_key(p)
        hit = self._baseline_cache.get(key)
        if hit and time.time() - hit[0] < self.s.index_refresh_s:
            return hit[2], hit[1]
        ids, tokens = set(), 0
        for t in self.tools().values():
            if self.policy.can_see(p, t):
                ids.add(t.id)
                tokens += t.tokens_full
        self._baseline_cache[key] = (time.time(), tokens, ids)
        return ids, tokens

    def _get_tool(self, p: Principal, tool_id: str) -> ToolRecord:
        tool = self.tools().get(tool_id) or self.store.get_tool(tool_id)
        if tool is None:
            raise NotFoundError(f"unknown tool '{tool_id}'. Use action=search to find tools.")
        if tool.quarantined:
            raise QuarantinedError(f"'{tool_id}' is quarantined: {tool.quarantine_reason}")
        if not self.policy.can_see(p, tool):
            raise ForbiddenError(f"not allowed to use '{tool_id}'")
        return tool

    # ------------------------------------------------------------------------------------------ dispatch
    async def handle(self, p: Principal, req: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Run one gateway action. Returns (response payload, is_error)."""
        action = str(req.get("action") or "").lower()
        started = time.time()
        _, baseline = self.visible(p)
        kind, original = action, 0
        try:
            self.limiter.check(p)
            if action == "search":
                payload = self.search(p, str(req.get("query") or ""), req.get("top_k"), bool(req.get("include_schema")))
            elif action == "describe":
                payload = self.describe(p, req.get("tools") or ([req["tool"]] if req.get("tool") else []))
            elif action == "execute":
                payload, original, kind = await self.execute(p, req)
            elif action == "code":
                payload, original = await self.code(p, req)
            elif action == "job":
                payload, original, kind = self.job(p, req)
            else:
                raise InvalidArgumentsError("action must be one of: search, describe, execute, code, job")
            is_error = payload.get("ok") is False
        except GatewayError as e:
            payload, is_error = {"ok": False, "error": e.info().model_dump()}, True
            if e.code in ("invalid_arguments",) and req.get("tool"):
                payload["hint"] = "call action=describe for the exact input schema"
        response_tokens = self.counter.count_text(_dump(payload))
        self.meter.record_call(p.tenant, kind or "invalid", baseline_defs=baseline, gateway_def=self.gateway_def_tokens,
                               response_tokens=response_tokens, original_result_tokens=original, error=is_error)
        audit(f"gateway.{kind or 'invalid'}", p, "error" if is_error else "ok", tool=req.get("tool"),
              arg_keys=sorted((req.get("arguments") or {}).keys()) if isinstance(req.get("arguments"), dict) else None,
              masked=(payload.get("meta") or {}).get("masked"),
              latency_ms=int((time.time() - started) * 1000), response_tokens=response_tokens)
        return payload, is_error

    # ------------------------------------------------------------------------------------------ actions
    def search(self, p: Principal, query: str, top_k: Any = None, include_schema: bool = False) -> dict[str, Any]:
        query = query.strip()
        if not query or len(query) > 500:
            raise InvalidArgumentsError("query must be 1-500 characters describing what you want to do")
        k = int(top_k or self.s.search_top_k)
        k = max(1, min(k, self.s.search_max_top_k))
        allowed, _ = self.visible(p)
        cache_key = f"search:{self.policy.policy_key(p)}:{k}:{self.index.current().size}:{query.lower()}"
        cached = self.store.cache_get(cache_key)
        if cached:
            results = json.loads(cached)
        else:
            subqueries = split_query(query)
            results = []
            if len(subqueries) == 1:
                hits = self.index.search(query, k, allowed)
                results = [{"h": h.tool_id, "s": h.score} for h in hits if h.score >= self.s.min_search_score]
            else:  # multi-intent request: search each part, interleave so every intent gets its best tools
                per = max(2, k // len(subqueries) + 1)
                groups = [self.index.search(sq, per, allowed) for sq in subqueries]
                seen: set[str] = set()
                for rank in range(per):
                    for g in groups:
                        if rank < len(g) and g[rank].tool_id not in seen:
                            seen.add(g[rank].tool_id)
                            results.append({"h": g[rank].tool_id, "s": g[rank].score})
                results = results[: max(k, len(subqueries))]  # honor top_k; at least one per intent
            self.store.cache_put(cache_key, _dump(results), ttl_s=300)
        tools = self.tools()
        cards = []
        for r in results:
            t = tools.get(r["h"])
            if t:
                card = t.card()
                card["score"] = r["s"]
                cards.append(card)
        self._remember_search(p, [c["tool"] for c in cards])
        out: dict[str, Any] = {"results": cards}
        if not cards:
            out["hint"] = "no matching tools you are allowed to use; try different words"
        elif include_schema and cards:
            top = tools[cards[0]["tool"]]
            out["top_schema"] = describe_payload(top)
        else:
            out["next"] = "describe the tool you pick (action=describe), then execute it"
        return out

    def describe(self, p: Principal, tool_ids: list[str]) -> dict[str, Any]:
        if not tool_ids:
            raise InvalidArgumentsError("give 'tools': [tool ids from search] (max 3)")
        if len(tool_ids) > 3:
            raise InvalidArgumentsError("describe at most 3 tools at a time")
        out = []
        for tid in tool_ids:
            cache_key = f"describe:{tid}"
            tool = self._get_tool(p, str(tid))
            cached = self.store.cache_get(f"{cache_key}:{tool.schema_hash}")
            if cached:
                out.append(json.loads(cached))
                continue
            d = describe_payload(tool)
            self.store.cache_put(f"{cache_key}:{tool.schema_hash}", _dump(d), ttl_s=86400)
            out.append(d)
        return {"tools": out}

    async def execute(self, p: Principal, req: dict[str, Any]) -> tuple[dict[str, Any], int, str]:
        tool_id = str(req.get("tool") or "")
        if not tool_id:
            raise InvalidArgumentsError("execute needs 'tool' (an id from search)")
        tool = self._get_tool(p, tool_id)
        args = req.get("arguments") or {}
        if tool.destructive and self.config.security.require_confirm_for_destructive:
            if not self.policy.can_run_destructive(p):
                raise ForbiddenError(f"'{tool_id}' is destructive and your role may not run destructive tools")
            if req.get("confirm") is not True:
                raise ConfirmationRequiredError(
                    f"'{tool_id}' is destructive. Confirm with the user, then repeat the call with confirm=true.")
        validate_arguments(tool_id, tool.input_schema, args)
        check_arguments(tool_id, args, self.config.security.dlp)
        self._record_selection(p, tool_id)

        mode = str(req.get("mode") or "auto").lower()
        exp = expected_duration(tool, self.store.get_durations(tool_id))
        go_async = mode == "async" or (mode == "auto" and exp is not None and exp > self.s.sync_timeout_s * 0.8)
        if req.get("callback_url") and mode != "sync":
            go_async = True
        if go_async:
            return self._submit(p, tool, args, req)

        server, _, name = tool_id.partition(".")
        started = time.time()
        try:
            raw = await self.upstreams.call_tool(server, name, args, timeout_s=self.s.sync_timeout_s,
                                                 retry_safe=tool.read_only or tool.idempotent, user=User.of(p))
        except UpstreamTimeoutError:
            self.store.record_duration(tool_id, self.s.sync_timeout_s * 1.5)  # learn: next call goes async
            if tool.read_only or tool.idempotent:
                payload, original, _ = self._submit(p, tool, args, req)
                payload["note"] = "tool exceeded the sync limit and was re-run as a background job (safe: read-only)"
                return payload, original, "job_submit"
            raise GatewayError(
                f"'{tool_id}' exceeded {int(self.s.sync_timeout_s)}s. It may still have run upstream. It is now "
                "marked long-running: retry with mode='async' (it will not be retried automatically because it "
                "is not read-only).", code="timeout_retry_async", retryable=True) from None
        duration = time.time() - started
        self.store.record_duration(tool_id, duration)
        res = protect_result(normalize(tool_id, raw), self.config.security.dlp)
        res.meta["latency_ms"] = int(duration * 1000)
        trimmed, original = fit_to_budget(res, self.counter, int(req.get("max_tokens") or self.s.response_token_budget))
        return trimmed.to_agent(), original, "execute"

    async def code(self, p: Principal, req: dict[str, Any]) -> tuple[dict[str, Any], int]:
        """Returns (payload, tokens the model would have read had it made the script's calls itself)."""
        if not self.s.code_enabled:
            raise ForbiddenError("action=code is disabled on this gateway")
        code = str(req.get("code") or "")
        if not code.strip():
            raise InvalidArgumentsError("code needs 'code': a short Python script")
        used: dict[str, int] = {}
        seen_tokens = 0
        masked: dict[str, int] = {}

        async def call_tool(tool_id: str, args: dict[str, Any], left_s: float) -> NormalizedResult:
            nonlocal seen_tokens
            self.limiter.check(p)
            tool = self._get_tool(p, tool_id)
            if not tool.read_only:
                raise ForbiddenError("only read-only tools can be called from code; use action=execute")
            exp = expected_duration(tool, self.store.get_durations(tool_id))
            if exp is not None and exp > self.s.code_timeout_s:
                raise InvalidArgumentsError("this tool runs too long for code; use action=execute")
            validate_arguments(tool_id, tool.input_schema, args)
            check_arguments(tool_id, args, self.config.security.dlp)
            server, _, name = tool_id.partition(".")
            started = time.time()
            raw = await self.upstreams.call_tool(server, name, args, timeout_s=min(left_s, self.s.sync_timeout_s),
                                                 retry_safe=True, user=User.of(p))
            self.store.record_duration(tool_id, time.time() - started)
            res = protect_result(normalize(tool_id, raw), self.config.security.dlp)
            for kind, n in res.meta.get("masked", {}).items():
                masked[kind] = masked.get(kind, 0) + n
            seen_tokens += self.counter.count_text(_dump(res.to_agent()))
            if tool_id not in used:
                self._record_selection(p, tool_id)
            used[tool_id] = used.get(tool_id, 0) + 1
            audit("gateway.code_call", p, "ok" if res.ok else "error", tool=tool_id, arg_keys=sorted(args))
            return res

        out = await run_code(code, call_tool, timeout_s=self.s.code_timeout_s, max_calls=self.s.code_max_calls,
                             max_steps=self.s.code_max_steps)
        res = NormalizedResult(ok=True, tool="code", structured=out,
                               meta={"calls": used, "tokens_processed": seen_tokens,
                                     **({"masked": masked} if masked else {})})
        trimmed, _ = fit_to_budget(res, self.counter, int(req.get("max_tokens") or self.s.response_token_budget))
        return trimmed.to_agent(), seen_tokens

    def _submit(self, p: Principal, tool: ToolRecord, args: dict[str, Any], req: dict[str, Any]
                ) -> tuple[dict[str, Any], int, str]:
        job, created = self.jobs.submit(p, tool, args, req.get("idempotency_key"), req.get("callback_url"))
        out = {"ok": True, "tool": tool.id, "job": job.public()}
        out["next"] = ("job is running in the background: you may end your turn; a webhook fires on completion"
                       if job.callback_url else "poll with action=job op=status after poll_after_s seconds")
        if not created:
            out["note"] = "idempotency_key matched an existing job; no new run was started"
        return out, 0, "job_submit"

    def job(self, p: Principal, req: dict[str, Any]) -> tuple[dict[str, Any], int, str]:
        job_id = str(req.get("job_id") or "")
        op = str(req.get("op") or "status").lower()
        if not job_id:
            raise InvalidArgumentsError("job needs 'job_id'")
        if op == "status":
            return {"ok": True, "job": self.jobs.get(p, job_id).public()}, 0, "job_status"
        if op == "cancel":
            return {"ok": True, "job": self.jobs.cancel(p, job_id).public()}, 0, "job_cancel"
        if op == "result":
            res, original = self.jobs.result(p, job_id, int(req.get("max_tokens") or self.s.response_token_budget))
            return res.to_agent(), original, "job_result"
        raise InvalidArgumentsError("op must be status, result or cancel")

    # ------------------------------------------------------------------------------------------ accuracy signal
    def _remember_search(self, p: Principal, tool_ids: list[str]) -> None:
        key = f"lastsearch:{p.tenant}:{p.subject}"
        recent = json.loads(self.store.cache_get(key) or "[]")
        recent = ([tool_ids] + recent)[:RECENT_SEARCHES]
        self.store.cache_put(key, _dump(recent), ttl_s=LAST_SEARCH_TTL_S)

    def _record_selection(self, p: Principal, tool_id: str) -> None:
        """Online accuracy: rank of the executed tool in the most recent search (of the last few) that returned it.
        Executions with no search in the last 15 minutes are not counted (the agent already knew the tool)."""
        raw = self.store.cache_get(f"lastsearch:{p.tenant}:{p.subject}")
        if not raw:
            return
        recent: list[list[str]] = json.loads(raw)
        rank = next((ids.index(tool_id) + 1 for ids in recent if tool_id in ids), None)
        self.meter.record_selection(p.tenant, rank)

    # ------------------------------------------------------------------------------------------ admin helpers
    def result_from_raw(self, tool_id: str, raw: Any) -> NormalizedResult:
        return normalize(tool_id, raw)
