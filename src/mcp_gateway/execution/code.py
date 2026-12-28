"""`action=code`: run a short script that calls tools and returns only what it prints.

Large or repeated tool results are processed here, inside the gateway, and never enter the model's context. Each
call made by the script passes the same checks as `execute` (role, quarantine, schema, rate limit) and must also be
read-only: a script cannot ask the user to confirm a change.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import anyio.from_thread
import anyio.to_thread

from mcp_gateway.errors import GatewayError, InvalidArgumentsError
from mcp_gateway.execution.sandbox import Sandbox, SandboxError
from mcp_gateway.models import NormalizedResult

PARALLEL_CALLS = 5

# (tool id, arguments, seconds left) -> the normalized result
CallTool = Callable[[str, dict[str, Any], float], Awaitable[NormalizedResult]]


def result_value(res: NormalizedResult) -> Any:
    """What `call()` returns to the script: the tool's data without the envelope."""
    if res.structured is not None:
        return res.structured
    values = [b["data"] if b.get("type") == "json" else b.get("text", b) for b in res.content]
    return values[0] if len(values) == 1 else values


async def run_code(code: str, call_tool: CallTool, *, timeout_s: float, max_calls: int, max_steps: int) -> Any:
    deadline = time.monotonic() + timeout_s
    made = 0

    async def one(tool: Any, arguments: Any) -> Any:
        if not isinstance(tool, str) or not isinstance(arguments, dict):
            raise SandboxError('use call("server.tool", {"argument": value})')
        left = deadline - time.monotonic()
        if left <= 0:
            raise SandboxError("time limit exceeded")
        try:
            res = await call_tool(tool, arguments, left)
        except GatewayError as e:
            raise SandboxError(f"{tool}: {e.code}: {e.message}"[:600]) from None
        if not res.ok:
            raise SandboxError(f"{tool} failed: {res.error.message if res.error else 'unknown error'}"[:600])
        return result_value(res)

    async def many(calls: list[tuple[Any, Any]]) -> list[Any]:
        results: list[Any] = [None] * len(calls)
        errors: list[SandboxError] = []
        slots = anyio.Semaphore(PARALLEL_CALLS)

        async def worker(i: int, tool: Any, arguments: Any) -> None:
            async with slots:
                if errors:
                    return
                try:
                    results[i] = await one(tool, arguments)
                except SandboxError as e:
                    errors.append(e)

        async with anyio.create_task_group() as tg:
            for i, (tool, arguments) in enumerate(calls):
                tg.start_soon(worker, i, tool, arguments)
        if errors:
            raise errors[0]
        return results

    def count(n: int) -> None:
        nonlocal made
        made += n
        if made > max_calls:
            raise SandboxError(f"too many tool calls (limit {max_calls})")

    def call(tool: Any, arguments: Any = None) -> Any:
        count(1)
        return anyio.from_thread.run(one, tool, {} if arguments is None else arguments)

    def call_many(calls: Any) -> Any:
        if not isinstance(calls, list) or not all(isinstance(c, (list, tuple)) and len(c) == 2 for c in calls):
            raise SandboxError('use call_many([["server.tool", {"argument": value}], ...])')
        count(len(calls))
        return anyio.from_thread.run(many, [(c[0], c[1]) for c in calls])

    sandbox = Sandbox({"call": call, "call_many": call_many}, max_steps=max_steps, deadline=deadline)
    try:
        # The interpreter is synchronous, so it runs in a worker thread and hops back to the event loop for calls.
        return await anyio.to_thread.run_sync(sandbox.run, code)
    except SandboxError as e:
        raise InvalidArgumentsError(str(e), code="code_error") from None
