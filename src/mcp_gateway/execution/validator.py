"""Validate tool arguments against the upstream JSON schema before any upstream call is made."""

from __future__ import annotations

from functools import lru_cache
from typing import Any

import jsonschema
from jsonschema.validators import validator_for

from mcp_gateway.errors import InvalidArgumentsError

MAX_ARG_BYTES = 256 * 1024


@lru_cache(maxsize=2048)
def _validator(schema_json: str) -> jsonschema.protocols.Validator:
    import json

    schema = json.loads(schema_json)
    cls = validator_for(schema, default=jsonschema.Draft202012Validator)
    cls.check_schema(schema)
    return cls(schema)


def validate_arguments(tool_id: str, schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    import json

    if not isinstance(arguments, dict):
        raise InvalidArgumentsError("arguments must be a JSON object")
    if len(json.dumps(arguments, default=str)) > MAX_ARG_BYTES:
        raise InvalidArgumentsError(f"arguments exceed {MAX_ARG_BYTES // 1024} KB")
    try:
        validator = _validator(json.dumps(schema or {"type": "object"}, sort_keys=True))
    except jsonschema.SchemaError:
        return  # an invalid upstream schema cannot be enforced; the upstream will validate
    errors = sorted(validator.iter_errors(arguments), key=lambda e: list(e.path))
    if errors:
        msgs = []
        for e in errors[:5]:
            where = "/".join(str(p) for p in e.path) or "(root)"
            msgs.append(f"{where}: {e.message[:160]}")
        raise InvalidArgumentsError(f"invalid arguments for {tool_id}: " + "; ".join(msgs))
