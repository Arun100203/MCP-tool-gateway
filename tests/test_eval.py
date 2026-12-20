from __future__ import annotations

import pytest

from eval.benchmark import Turn, _replay, simulate_task
from eval.retrieval_eval import score
from mcp_gateway.search.embeddings import _stem
from mcp_gateway.search.intent import agreement, query_action, tool_action


@pytest.mark.parametrize("word,stem", [("issues", "issue"), ("issue", "issue"), ("queries", "query"),
                                       ("labelled", "label"), ("running", "run"), ("status", "status"),
                                       ("branches", "branch")])
def test_stemmer(word, stem):
    assert _stem(word) == stem


@pytest.mark.parametrize("query,action", [("list open bugs", "list"), ("delete the branch", "delete"),
                                          ("file a bug report", "create"), ("post to #deploys", "send"),
                                          ("find where foo is defined", "search"), ("show PR 42", "get"),
                                          ("trigger the deploy pipeline", "run"), ("hello", None)])
def test_query_action(query, action):
    assert query_action(query) == action


def test_tool_action_and_agreement():
    assert tool_action("slack_send_message") == "send"
    assert tool_action("listPullRequests") == "list"
    assert agreement("search", "list") > agreement("search", "create") == 0.0
    assert agreement(None, "list") == 0.0


def test_retrieval_score():
    s = score(["a", "b", "c"], ["b"], 5)
    assert s["top1"] == 0 and s["recall@3"] == 1 and s["mrr"] == 0.5
    assert score(["x"], ["b"], 5)["mrr"] == 0


def test_cache_replay_math():
    turns = [Turn(1000, 10), Turn(100, 10)]
    plain = _replay(turns, "d", False, 1.0, 1.0, 1)
    cached = _replay(turns, "d", True, 1.0, 1.0, 1)
    assert plain.input_tokens == 1000 + 1110
    assert cached.cost_usd < plain.cost_usd


async def test_simulated_dynamic_beats_direct(container):
    task = {"id": "t", "prompt": "Run a revenue query", "steps": [
        {"query": "run sql query on the warehouse", "tool": "data.run_sql_query",
         "arguments": {"sql": "select 1", "limit": 300}}]}
    out = await simulate_task(container, task, 4.0, 20.0)
    res = {r["strategy"]: r for r in out["results"]}
    assert out["search_ranks"] == [1]
    assert res["dynamic"]["input_tokens"] < res["direct"]["input_tokens"]
    assert res["dynamic_cached"]["cost_usd"] < res["direct_cached"]["cost_usd"]


async def test_llm_loop_with_fake_client(container):
    """The real-Claude benchmark loop, driven by a scripted fake client (no network, no cost)."""
    import argparse
    from types import SimpleNamespace as NS

    from eval.benchmark import run_llm_task

    def usage(i, o):
        return NS(input_tokens=i, output_tokens=o, cache_creation_input_tokens=0, cache_read_input_tokens=0)

    script = {
        "dynamic": [
            NS(stop_reason="tool_use", usage=usage(900, 40), content=[NS(type="tool_use", id="a", name="tool_gateway",
               input={"action": "search", "query": "run sql query", "include_schema": True})]),
            NS(stop_reason="tool_use", usage=usage(1500, 40), content=[NS(type="tool_use", id="b", name="tool_gateway",
               input={"action": "execute", "tool": "data.run_sql_query", "arguments": {"sql": "select 1"}})]),
            NS(stop_reason="end_turn", usage=usage(2500, 60), content=[NS(type="text", text="done")]),
        ],
        "direct": [
            NS(stop_reason="tool_use", usage=usage(7000, 40), content=[NS(type="tool_use", id="c",
               name="data__run_sql_query", input={"sql": "select 1"})]),
            NS(stop_reason="end_turn", usage=usage(9000, 60), content=[NS(type="text", text="done")]),
        ],
    }
    seen_tools = {}

    class FakeMessages:
        def __init__(self, mode):
            self.mode, self.i = mode, 0

        def create(self, **kw):
            seen_tools[self.mode] = [t["name"] for t in kw["tools"]]
            assert kw["model"] == "claude-opus-5-5" and "thinking" not in kw
            r = script[self.mode][self.i]
            self.i += 1
            return r

    args = argparse.Namespace(model="claude-opus-5-5", provider="bedrock-fake", effort="medium")
    task = {"id": "t", "prompt": "revenue", "steps": [{"tool": "data.run_sql_query"}]}
    for mode in ("dynamic", "direct"):
        client = NS(messages=FakeMessages(mode))
        out = await run_llm_task(container, client, args, task, mode, 4.0, 20.0)
        assert out["success"] and out["stop_reason"] == "end_turn"
    assert seen_tools["dynamic"] == ["tool_gateway"]
    assert len(seen_tools["direct"]) > 40 and "data__run_sql_query" in seen_tools["direct"]
