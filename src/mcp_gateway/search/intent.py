"""Action-intent signal for ranking.

Tool names are conventionally verb_noun (list_issues, create_issue, get_issue). Lexical and embedding similarity
match the noun well but often confuse the verb ("which PRs need review" vs review_pull_request). This module
guesses the action a query asks for and the action a tool performs, so the ranker can reward agreement.
It is deliberately small and rule-based: a cheap tie-breaker, not a classifier.
"""

from __future__ import annotations

import re

# Canonical actions and the tool-name verbs that perform them.
TOOL_VERBS: dict[str, str] = {
    "list": "list", "get": "get", "read": "get", "describe": "get", "fetch": "get", "show": "get", "lookup": "get",
    "create": "create", "add": "create", "new": "create", "open": "create", "insert": "create", "book": "create",
    "delete": "delete", "remove": "delete", "drop": "delete",
    "search": "search", "find": "search", "query": "search",
    "send": "send", "post": "send", "notify": "send", "email": "send",
    "update": "update", "edit": "update", "set": "update", "transition": "update", "assign": "update",
    "move": "update", "rename": "update",
    "run": "run", "trigger": "run", "execute": "run", "start": "run", "dispatch": "run",
    "merge": "merge", "review": "review", "approve": "review",
    "export": "export", "download": "export", "forecast": "forecast", "predict": "forecast",
}

# Verb tokens (raw and canonical): excluded from name matching, which should reward shared nouns.
ACTION_WORDS: frozenset[str] = frozenset(TOOL_VERBS) | frozenset(TOOL_VERBS.values())

# Ordered (first match wins) query cues. Kept generic: no tool- or dataset-specific words.
_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("delete", re.compile(r"\b(delete|remove|drop|erase|destroy|get rid of)\b")),
    ("merge", re.compile(r"\bmerge\b")),
    ("review", re.compile(r"\b(approve|request changes|review (pr|pull|it|this|the))\b")),
    ("export", re.compile(r"\b(export|download|dump)\b")),
    ("forecast", re.compile(r"\b(forecast|predict|projection|project(ed)? (revenue|growth))\b")),
    ("run", re.compile(r"\b(run|trigger|kick off|re-?run|deploy|execute|recompute|backfill)\b"
                       r"(?! (a )?(select|sql|query))")),
    ("create", re.compile(r"\b(create|new|add|make|file an?|raise|open an?|write up|book|schedule an?|"
                          r"set up|draft)\b")),
    ("update", re.compile(r"\b(update|edit|change|rename|move .* to|assign|give .* to|reassign|close|reopen)\b")),
    ("send", re.compile(r"\b(post|send|notify|message|tell|announce|dm|reply|email (the|a|an|to)|ping)\b")),
    ("search", re.compile(r"\b(find|search|look ?up|look for|where (is|are)|grep)\b")),
    ("list", re.compile(r"\b(list|all|which|any|what .* (are|exist|do i have)|show me (all|the) \w+s\b|"
                        r"recent|latest)\b")),
    # "show open PRs", "show the last 5 commits": a plural asks for a list, unless one item is named ("of PR 42").
    ("list", re.compile(r"^(?!.*(#|\b(pr|issue|number|request|commit)s? )\d)"
                        r"(show|see|view|get|give|display)( me)?( (all|the|my|our|open|closed|last|current|\d+))* "
                        r"(?!(status|details|contents|comments|notes|access)\b)([a-z]+ )?"
                        r"(?!(status|details|contents|comments|notes|access)\b)[a-z]+s\b(?! of\b)")),
    ("get", re.compile(r"\b(show|get|read|view|open|details?|status of|what is|why did|who is|inspect)\b")),
]


# Read-style actions overlap: "find the failing build" is usually served by a list_* tool, "show PR 4" by get_*.
_COMPAT: dict[str, dict[str, float]] = {
    "search": {"search": 1.0, "list": 0.7, "get": 0.4},
    "list": {"list": 1.0, "search": 0.6, "get": 0.3},
    "get": {"get": 1.0, "list": 0.4, "search": 0.3},
}


def agreement(q_action: str | None, t_action: str | None) -> float:
    """0..1: how well a tool's action serves the query's action."""
    if not q_action or not t_action:
        return 0.0
    if q_action == t_action:
        return 1.0
    return _COMPAT.get(q_action, {}).get(t_action, 0.0)


def query_action(query: str) -> str | None:
    q = query.lower()
    for action, rx in _RULES:
        if rx.search(q):
            return action
    return None


def tool_action(name: str) -> str | None:
    """Action of a tool from its name: first verb-like segment (slack_send_message -> send)."""
    for part in re.split(r"[_\-.]|(?<=[a-z])(?=[A-Z])", name):
        verb = TOOL_VERBS.get(part.lower())
        if verb:
            return verb
    return None
