"""Registry sync: discover tools from every upstream, sanitize, pin, count tokens, embed, publish the index."""

from __future__ import annotations

import time

import mcp_types as types

from mcp_gateway.config import GatewayConfig, UpstreamServerConfig
from mcp_gateway.logging import get_logger, log_event
from mcp_gateway.metrics.tokens import TokenCounter, tool_definition
from mcp_gateway.models import SyncReport, ToolRecord
from mcp_gateway.registry.compact import compact_schema
from mcp_gateway.registry.sanitize import clean_schema, clean_text, schema_hash, suspicious_reasons
from mcp_gateway.search.index import ToolIndex
from mcp_gateway.search.retriever import IndexManager
from mcp_gateway.storage.base import Store
from mcp_gateway.upstream.manager import UpstreamManager

log = get_logger(__name__)


def marked_read_only(tool: types.Tool, up: UpstreamServerConfig | None) -> bool:
    """The vendor says so, or the server is reached with a role that can only read."""
    if up and up.aws_auth and tool.name in up.aws_auth.read_only_tools:
        return True
    return bool(tool.annotations and tool.annotations.read_only_hint)


def to_record(server: str, tool: types.Tool, cfg: GatewayConfig, previous: ToolRecord | None,
              counter: TokenCounter, added: bool = False) -> ToolRecord:
    """`added`: this server was synced before, but without this tool."""
    sec = cfg.security
    raw_desc = tool.description or ""
    raw_schema = tool.input_schema or {"type": "object"}
    desc = clean_text(raw_desc, sec.max_description_chars)
    schema = clean_schema(raw_schema)
    h = schema_hash(desc, schema)
    ann = tool.annotations
    upstream_cfg = cfg.upstream(server)
    override = upstream_cfg.tools.get(tool.name) if upstream_cfg else None
    tool_id = f"{server}.{tool.name}"
    read_only = marked_read_only(tool, upstream_cfg)

    rec = ToolRecord(
        id=tool_id,
        server=server,
        name=tool.name,
        title=clean_text(tool.title or (ann.title if ann else None), 120) or None,
        description=desc,
        input_schema=schema,
        output_schema=tool.output_schema,
        read_only=read_only,
        destructive=bool(ann and ann.destructive_hint) and not read_only,
        idempotent=read_only or bool(ann and ann.idempotent_hint),
        tags=sorted(set((upstream_cfg.tags if upstream_cfg else []) + (override.tags if override else []))),
        schema_hash=h,
        approved_hash=previous.approved_hash if previous else h,
    )
    if override:
        rec.expected_duration_s = override.expected_duration_s
        rec.max_runtime_s = override.max_runtime_s
        rec.disabled = override.disabled
        rec.search_hints = override.search_hints
        if override.idempotent is not None:
            rec.idempotent = override.idempotent
    elif previous:
        rec.expected_duration_s = previous.expected_duration_s
    # Quarantine rules
    reasons = suspicious_reasons(raw_desc, raw_schema) if sec.quarantine_suspicious else []
    approved = previous is not None and not previous.quarantined and previous.approved_hash == h
    loosened = previous is not None and ((rec.read_only and not previous.read_only)
                                         or (previous.destructive and not rec.destructive))
    if previous and previous.quarantined and previous.schema_hash == h:
        rec.quarantined, rec.quarantine_reason = True, previous.quarantine_reason
    if approved and not (sec.pin_schemas and loosened):
        pass  # an admin accepted exactly this text, or it passed when it was first seen
    elif reasons:
        rec.quarantined, rec.quarantine_reason = True, "suspicious description: " + "; ".join(reasons)[:300]
    elif sec.pin_schemas and previous and rec.approved_hash != h:
        rec.quarantined = True
        rec.quarantine_reason = "description or schema changed since approval; run `mcp-gateway tools approve`"
    elif sec.pin_schemas and loosened:
        rec.quarantined = True
        rec.quarantine_reason = "the server now calls this tool safer than before; run `mcp-gateway tools approve`"
    elif sec.quarantine_new_tools and added:
        rec.quarantined = True
        rec.quarantine_reason = "new tool on a known server; run `mcp-gateway tools approve`"
    # Token sizes (exact with the Anthropic counter, cached by content so re-syncs are free)
    rec.tokens_full = counter.count_tool(tool_definition(tool_id, desc, schema))
    rec.tokens_card = counter.count_text(str(rec.card()))
    return rec


async def sync_registry(cfg: GatewayConfig, store: Store, upstreams: UpstreamManager, index_mgr: IndexManager,
                        counter: TokenCounter, only: list[str] | None = None) -> SyncReport:
    started = time.time()
    report = SyncReport()
    existing = {t.id: t for t in store.list_tools()}
    seen: set[str] = set()
    records: list[ToolRecord] = []
    failed_servers: set[str] = set()

    for up in cfg.upstreams:
        if not up.enabled or (only and up.name not in only):
            # keep records of servers we did not sync this time
            keep = [t for t in existing.values()
                    if t.server == up.name and up.enabled and (t.read_only or not up.read_only)]
            records.extend(keep)
            seen.update(t.id for t in keep)
            continue
        try:
            tools = await upstreams.list_tools(up.name)
        except Exception as e:  # noqa: BLE001 - one broken upstream must not break the registry
            failed_servers.add(up.name)
            report.servers[up.name] = {"ok": False, "error": str(e)[:300]}
            keep = [t for t in existing.values() if t.server == up.name and (t.read_only or not up.read_only)]
            records.extend(keep)
            seen.update(t.id for t in keep)
            continue
        known = any(t.server == up.name for t in existing.values())
        recs = [to_record(up.name, t, cfg, existing.get(f"{up.name}.{t.name}"), counter,
                          added=known and f"{up.name}.{t.name}" not in existing) for t in tools
                if not up.read_only or marked_read_only(t, up)]
        records.extend(recs)
        seen.update(r.id for r in recs)
        q = [r.id for r in recs if r.quarantined]
        report.quarantined.extend(q)
        report.servers[up.name] = {"ok": True, "tools": len(recs), "quarantined": len(q),
                                   "tokens_if_exposed_directly": sum(r.tokens_full for r in recs)}

    removed = [tid for tid in existing if tid not in seen]
    store.put_tools(records)
    if removed:
        store.delete_tools(removed)
    report.removed = removed

    index, stats = ToolIndex.build([r for r in records if not r.quarantined], index_mgr.embedder,
                                   previous=index_mgr.current())
    index_mgr.publish(index)
    report.total_tools = len(records)
    report.embedded = stats["embedded"]
    report.reused_embeddings = stats["reused"]
    report.duration_s = round(time.time() - started, 2)
    log_event(log, "registry synced", tools=report.total_tools, embedded=report.embedded,
              quarantined=len(report.quarantined), failed=sorted(failed_servers))
    return report


def approve_tool(store: Store, tool_id: str) -> ToolRecord:
    """Admin action: accept the current description/schema of a quarantined tool."""
    rec = store.get_tool(tool_id)
    if rec is None:
        raise KeyError(tool_id)
    rec.approved_hash = rec.schema_hash
    rec.quarantined = False
    rec.quarantine_reason = ""
    store.put_tools([rec])
    return rec


def describe_payload(rec: ToolRecord) -> dict:
    """What `describe` returns for one tool: compact, validation-equivalent schema plus behavior hints."""
    out: dict = {"tool": rec.id, "description": rec.description, "input_schema": compact_schema(rec.input_schema)}
    hints = {}
    if rec.read_only:
        hints["read_only"] = True
    if rec.destructive:
        hints["destructive"] = True
        hints["requires_confirm"] = True
    if rec.expected_duration_s:
        hints["expected_duration_s"] = int(rec.expected_duration_s)
    if hints:
        out["hints"] = hints
    return out
