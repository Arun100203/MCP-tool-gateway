from __future__ import annotations

import pytest

from mcp_gateway.models import ToolRecord
from mcp_gateway.orchestration.planner import split_query
from mcp_gateway.search.embeddings import HashingEmbedder
from mcp_gateway.search.index import ToolIndex


def _tool(server: str, name: str, desc: str, h: str = "h1") -> ToolRecord:
    return ToolRecord(id=f"{server}.{name}", server=server, name=name, description=desc, schema_hash=h)


TOOLS = [
    _tool("git", "create_issue", "Create a new issue (bug report) in a repository"),
    _tool("git", "merge_pull_request", "Merge a pull request into the base branch"),
    _tool("chat", "send_message", "Post a message to a Slack channel"),
    _tool("db", "run_sql_query", "Run a read-only SQL query against the warehouse"),
    _tool("cal", "create_event", "Create a calendar event and invite attendees"),
]


def test_hybrid_search_ranks_expected_tool_first():
    idx, stats = ToolIndex.build(TOOLS, HashingEmbedder(256))
    assert stats == {"embedded": 5, "reused": 0}
    emb = HashingEmbedder(256)
    for query, expected in [("open a bug ticket", "git.create_issue"), ("post to slack", "chat.send_message"),
                            ("query the database with sql", "db.run_sql_query"),
                            ("schedule a meeting", "cal.create_event"), ("merge PR", "git.merge_pull_request")]:
        hits = idx.search(emb.embed([query])[0], query, top_k=3)
        assert hits[0].tool_id == expected, (query, hits)
        assert 0 < hits[0].score <= 1


def test_permission_filter_is_applied_before_ranking():
    idx, _ = ToolIndex.build(TOOLS, HashingEmbedder(256))
    q = "open a bug ticket"
    hits = idx.search(HashingEmbedder(256).embed([q])[0], q, top_k=5, allowed={"chat.send_message"})
    assert [h.tool_id for h in hits] == ["chat.send_message"]
    assert idx.search(HashingEmbedder(256).embed([q])[0], q, allowed=set()) == []


def test_serialization_roundtrip_and_embedding_reuse():
    emb = HashingEmbedder(256)
    idx, _ = ToolIndex.build(TOOLS, emb)
    restored = ToolIndex.from_bytes(idx.to_bytes())
    assert restored.ids == idx.ids and restored.embedder_id == emb.id
    changed = [t.model_copy(update={"schema_hash": "h2"}) if t.name == "create_event" else t for t in TOOLS]
    _, stats = ToolIndex.build(changed, emb, previous=restored)
    assert stats == {"embedded": 1, "reused": 4}


@pytest.mark.parametrize("q,parts", [
    ("find the failing build and then post it to slack", 2),
    ("create a ticket; email the customer", 2),
    ("list open pull requests", 1),
    ("search tables and create a dashboard", 2),
])
def test_split_query(q, parts):
    assert len(split_query(q)) == parts


def test_compact_schema_keeps_user_names_and_collapses_optional_nullables():
    from mcp_gateway.registry.compact import compact_schema

    schema = {"$schema": "x", "title": "Args", "type": "object", "required": ["title", "must"],
              "properties": {
                  "title": {"type": "string", "title": "Title"},
                  "labels": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}],
                             "default": None, "description": "d"},
                  "must": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
              }}
    out = compact_schema(schema)
    assert "$schema" not in out and "title" not in out
    assert out["properties"]["title"] == {"type": "string"}  # property named "title" survives
    assert out["properties"]["labels"] == {"description": "d", "type": "array", "items": {"type": "string"}}
    assert "anyOf" in out["properties"]["must"]  # required: null may be meaningful, keep the union
