"""Token and cost savings accounting plus online tool-selection accuracy.

Per gateway call we compare what an agent would have paid with direct exposure against what it paid through the
gateway. The estimate is conservative:

* execute:     direct  = definitions of every tool the caller can see + the full upstream result
               gateway = the gateway tool definition + the (trimmed) result actually returned
* code:        direct  = all definitions + every result the script read;  gateway = definition + what it printed
* job submit:  direct  = all definitions;  gateway = definition + the small job handle
* job result:  direct  = the full result;  gateway = definition + the (trimmed) result
* search / describe / job status / cancel: pure discovery overhead -> direct = 0, gateway = definition + response

The end-to-end benchmark (eval/) measures the real numbers from LLM usage; this meter gives a live running estimate.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from mcp_gateway.config import GatewayConfig
from mcp_gateway.logging import emit_emf
from mcp_gateway.storage.base import Store


def today() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%d")


def last_days(n: int) -> list[str]:
    base = dt.datetime.now(dt.UTC).date()
    return [(base - dt.timedelta(days=i)).isoformat() for i in range(n)]


class SavingsMeter:
    def __init__(self, store: Store, config: GatewayConfig, env: str = "local", emf: bool = False) -> None:
        self.store = store
        self.config = config
        self.env = env
        self.emf = emf

    @property
    def price(self):  # noqa: ANN201
        return self.config.pricing[self.config.pricing_model]

    def usd_micros(self, tokens: int, cached: bool = False) -> int:
        per_tok = self.price.input_per_mtok / 1_000_000
        if cached:
            per_tok *= self.price.cache_read_multiplier
        return round(tokens * per_tok * 1_000_000)

    def record_call(self, tenant: str, kind: str, *, baseline_defs: int, gateway_def: int, response_tokens: int,
                    original_result_tokens: int = 0, error: bool = False) -> dict[str, int]:
        result = max(original_result_tokens, response_tokens)
        if kind in ("execute", "code"):  # direct exposure: all definitions + the full result in one turn
            direct, direct_defs, direct_result = baseline_defs + result, baseline_defs, result
        elif kind == "job_submit":  # the result arrives later via job_result
            direct, direct_defs, direct_result = baseline_defs, baseline_defs, 0
        elif kind == "job_result":
            direct, direct_defs, direct_result = result, 0, result
        else:  # search / describe / job status / cancel: discovery overhead only the gateway pays
            direct, direct_defs, direct_result = 0, 0, 0
        dynamic = gateway_def + response_tokens
        discovery = dynamic if direct == 0 else 0
        saved = direct - dynamic
        # With prompt caching, repeated tool definitions cost ~10% of the input price on both paths.
        direct_cached_usd = self.usd_micros(direct_defs, cached=True) + self.usd_micros(direct_result)
        dynamic_cached_usd = self.usd_micros(gateway_def, cached=True) + self.usd_micros(response_tokens)
        counters = {
            "calls": 1,
            f"calls_{kind}": 1,
            "errors": int(error),
            "direct_tokens": direct,
            "dynamic_tokens": dynamic,
            "saved_tokens": saved,
            "discovery_tokens": discovery,
            "truncation_saved_tokens": max(0, original_result_tokens - response_tokens),
            "saved_usd_micros": self.usd_micros(direct) - self.usd_micros(dynamic),
            "saved_usd_cached_micros": direct_cached_usd - dynamic_cached_usd,
        }
        self.store.add_usage(tenant, today(), counters)
        emit_emf("MCPGateway", {"SavedTokens": saved, "Calls": 1, "Errors": int(error)}, {"Env": self.env},
                 self.emf)
        return counters

    def record_selection(self, tenant: str, rank: int | None) -> None:
        """rank = 1-based position of the executed tool in the caller's latest search results; None = not found."""
        c: dict[str, int] = {"sel_total": 1}
        if rank is None:
            c["sel_miss"] = 1
        else:
            c["sel_hit1"] = int(rank <= 1)
            c["sel_hit3"] = int(rank <= 3)
            c["sel_hit5"] = int(rank <= 5)
            c["sel_rr_milli"] = round(1000 / rank)
        self.store.add_usage(tenant, today(), c)

    def report(self, tenant: str | None, days: int = 7) -> dict[str, Any]:
        rows = self.store.get_usage(tenant, last_days(days))
        tot: dict[str, int] = {}
        for r in rows:
            for k, v in r.items():
                if isinstance(v, int):
                    tot[k] = tot.get(k, 0) + v
        direct = tot.get("direct_tokens", 0)
        sel = tot.get("sel_total", 0)
        return {
            "tenant": tenant or "*",
            "days": days,
            "pricing_model": self.config.pricing_model,
            "calls": tot.get("calls", 0),
            "by_action": {k.removeprefix("calls_"): v for k, v in tot.items() if k.startswith("calls_")},
            "tokens": {
                "direct_exposure": direct,
                "dynamic_discovery": tot.get("dynamic_tokens", 0),
                "saved": tot.get("saved_tokens", 0),
                "saved_pct": round(100 * tot.get("saved_tokens", 0) / direct, 1) if direct else 0.0,
                "discovery_overhead": tot.get("discovery_tokens", 0),
                "saved_by_result_trimming": tot.get("truncation_saved_tokens", 0),
            },
            "cost_usd": {
                "saved": round(tot.get("saved_usd_micros", 0) / 1e6, 4),
                "saved_vs_prompt_cached_direct": round(tot.get("saved_usd_cached_micros", 0) / 1e6, 4),
            },
            "selection_accuracy": {
                "observed": sel,
                "hit_at_1": round(tot.get("sel_hit1", 0) / sel, 3) if sel else None,
                "hit_at_3": round(tot.get("sel_hit3", 0) / sel, 3) if sel else None,
                "hit_at_5": round(tot.get("sel_hit5", 0) / sel, 3) if sel else None,
                "mrr": round(tot.get("sel_rr_milli", 0) / 1000 / sel, 3) if sel else None,
                "executed_without_matching_search": tot.get("sel_miss", 0),
            },
            "daily": rows,
        }
