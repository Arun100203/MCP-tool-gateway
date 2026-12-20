"""Compact JSON schemas for `describe`: fewer tokens, same meaning for the agent reading them.

Compaction is for display only: arguments are always validated against the original upstream schema.
"""

from __future__ import annotations

from typing import Any

_DROP_KEYS = {"$schema", "$id", "title", "examples", "$comment", "readOnly", "writeOnly"}
_MAP_KEYS = {"properties", "patternProperties", "$defs", "definitions"}  # keys of these maps are user names


def _optional_nullable(prop: dict[str, Any]) -> dict[str, Any] | None:
    """`{"anyOf": [X, {"type": "null"}], "default": null}` -> X: an optional parameter the agent may omit.
    (Pydantic/Python servers emit this for every `x: T | None = None` argument.)"""
    branches = prop.get("anyOf")
    if not isinstance(branches, list) or len(branches) != 2 or prop.get("default", ...) is not None:
        return None
    rest = [b for b in branches if b != {"type": "null"}]
    if len(rest) != 1 or not isinstance(rest[0], dict):
        return None
    merged = {k: v for k, v in prop.items() if k not in ("anyOf", "default")}
    merged.update({k: v for k, v in rest[0].items() if k not in merged})
    return merged


def compact_schema(schema: Any, max_desc: int = 160, depth: int = 0) -> Any:
    if depth > 12:
        return schema
    if isinstance(schema, list):
        return [compact_schema(v, max_desc, depth + 1) for v in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k in _DROP_KEYS:
            continue
        if k == "description" and isinstance(v, str):
            out[k] = v if len(v) <= max_desc else v[: max_desc - 3].rstrip() + "..."
        elif k == "additionalProperties" and v is True:
            continue
        elif k in _MAP_KEYS and isinstance(v, dict):
            required = set(schema.get("required") or []) if k == "properties" else set()
            out[k] = {}
            for name, sub in v.items():
                if k == "properties" and name not in required and isinstance(sub, dict):
                    sub = _optional_nullable(sub) or sub
                out[k][name] = compact_schema(sub, max_desc, depth + 1)
        else:
            out[k] = compact_schema(v, max_desc, depth + 1)
    return out
