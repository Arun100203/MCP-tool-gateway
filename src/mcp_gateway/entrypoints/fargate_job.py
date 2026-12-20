"""Fargate entry point for one long-running job:  python -m mcp_gateway.entrypoints.fargate_job

The task receives MGW_JOB_ID, runs the upstream tool with no AWS time limit (the job's max_runtime_s still applies),
stores the result in S3, publishes the completion event and exits. On SIGTERM (scale-in, spot reclaim, StopTask) the
job is marked INTERRUPTED so it is never silently lost.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys

from mcp_gateway.container import get_container
from mcp_gateway.logging import get_logger, log_event

log = get_logger(__name__)


async def _main(job_id: str) -> int:
    c = get_container()
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()

    def on_term() -> None:
        log_event(log, "SIGTERM received; interrupting job", job_id=job_id)
        c.jobs.interrupt(job_id, "container stopped (SIGTERM)")
        if task:
            task.cancel()

    loop.add_signal_handler(signal.SIGTERM, on_term)
    job = await c.jobs.execute(job_id, runner="fargate")
    log_event(log, "job finished", job_id=job_id, status=job.status.value if job else "skipped")
    return 0


def main() -> None:
    job_id = os.environ.get("MGW_JOB_ID") or (sys.argv[1] if len(sys.argv) > 1 else "")
    if not job_id:
        print("MGW_JOB_ID is required", file=sys.stderr)
        sys.exit(2)
    try:
        sys.exit(asyncio.run(_main(job_id)))
    except asyncio.CancelledError:
        sys.exit(143)


if __name__ == "__main__":
    main()
