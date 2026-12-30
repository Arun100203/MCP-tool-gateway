"""Async job lifecycle for long-running tools.

QUEUED -> DISPATCHED (Fargate launched) -> RUNNING -> SUCCEEDED | FAILED | CANCELLED | TIMED_OUT | INTERRUPTED

* submit():  idempotent create + enqueue (SQS on AWS, a thread locally); returns in ~1 s
* process(): worker entry (SQS-triggered Lambda / local thread). Short jobs run inline, long ones start a Fargate task
* execute(): runs the upstream call with heartbeats, cancellation, a hard runtime cap, stores the full result in S3
* sweep():   marks jobs whose heartbeat stopped as INTERRUPTED (crash detection), enforces max runtime
"""

from __future__ import annotations

import json
import statistics
import time
from typing import Any

import anyio

from mcp_gateway.auth.connections import User
from mcp_gateway.config import GatewayConfig, Settings
from mcp_gateway.errors import (
    ConflictError,
    GatewayError,
    NotFoundError,
    RateLimitedError,
    UpstreamTimeoutError,
)
from mcp_gateway.execution.dlp import protect_result
from mcp_gateway.execution.normalizer import fit_to_budget, normalize
from mcp_gateway.jobs.backends import Dispatcher, Launcher, Notifier
from mcp_gateway.jobs.webhook import validate_callback_url
from mcp_gateway.logging import get_logger, log_event
from mcp_gateway.metrics.tokens import TokenCounter
from mcp_gateway.models import (
    TERMINAL_STATES,
    ErrorInfo,
    Job,
    JobEvent,
    JobStatus,
    NormalizedResult,
    Principal,
    ToolRecord,
    now,
)
from mcp_gateway.storage.base import BlobStore, Store
from mcp_gateway.upstream.manager import UpstreamManager

log = get_logger(__name__)
IDEMPOTENCY_TTL_S = 24 * 3600
ACTIVE = {JobStatus.QUEUED, JobStatus.DISPATCHED, JobStatus.RUNNING}


def expected_duration(tool: ToolRecord, durations: list[float]) -> float | None:
    """Configured expectation, or the observed p90 once a few runs exist."""
    observed = None
    if len(durations) >= 3:
        observed = statistics.quantiles(durations, n=10)[-1] if len(durations) >= 10 else max(durations)
    if tool.expected_duration_s and observed:
        return max(tool.expected_duration_s, observed)
    return tool.expected_duration_s or observed


def summarize(res: NormalizedResult, limit: int = 300) -> str:
    if not res.ok and res.error:
        return res.error.message[:limit]
    if res.structured is not None:
        s = json.dumps(res.structured, separators=(",", ":"), default=str)
    else:
        s = " ".join(b.get("text") or json.dumps(b.get("data", ""), default=str) for b in res.content)
    return s if len(s) <= limit else s[: limit - 1] + "…"


class JobService:
    def __init__(self, settings: Settings, config: GatewayConfig, store: Store, blobs: BlobStore,
                 dispatcher: Dispatcher, notifier: Notifier, upstreams: UpstreamManager, counter: TokenCounter,
                 launcher: Launcher | None = None, runner_kind: str = "lambda") -> None:
        self.s = settings
        self.config = config
        self.store = store
        self.blobs = blobs
        self.dispatcher = dispatcher
        self.notifier = notifier
        self.upstreams = upstreams
        self.counter = counter
        self.launcher = launcher
        self.runner_kind = runner_kind  # where process() runs inline: "lambda" or "local"

    # ------------------------------------------------------------------------------------------ API-facing
    def submit(self, p: Principal, tool: ToolRecord, arguments: dict[str, Any], idempotency_key: str | None,
               callback_url: str | None) -> tuple[Job, bool]:
        """Returns (job, created). created=False when the idempotency key matched an existing job."""
        if callback_url:
            tenant = self.config.tenant(p.tenant)
            validate_callback_url(callback_url, tenant.webhook_domains, self.config.security.allow_http_webhooks)
        max_rt = min(tool.max_runtime_s or self.s.default_max_runtime_s, self.s.hard_max_runtime_s)
        upstream = self.config.upstream(tool.server)
        personal = bool(upstream and upstream.user_auth)
        if personal and self.upstreams.connections:
            self.upstreams.connections.ensure(tool.server, User.of(p))
        job = Job(tenant=p.tenant, subject=p.subject, tool_id=tool.id, arguments=arguments,
                  idempotency_key=idempotency_key, callback_url=callback_url, max_runtime_s=max_rt,
                  eta_s=expected_duration(tool, self.store.get_durations(tool.id)),
                  read_only=tool.read_only or tool.idempotent, user_scoped=personal)
        if idempotency_key:
            claim = json.dumps([p.subject, idempotency_key]) if personal else idempotency_key
            existing = self.store.claim_idempotency(p.tenant, claim, job.job_id, IDEMPOTENCY_TTL_S)
            if existing:
                found = self.store.get_job(existing)
                if found:
                    return self.get(p, found.job_id), False  # applies the ownership check
        mine = sum((j.tenant, j.subject) == (p.tenant, p.subject) for j in self.store.list_active_jobs()
                   if j.status in ACTIVE)
        if mine >= self.s.max_active_jobs:  # a long job is a paid container: a runaway agent must not start hundreds
            raise RateLimitedError(f"you already have {mine} jobs running; wait for one to finish or cancel it")
        self.store.create_job(job)
        try:
            self.dispatcher.dispatch(job.job_id)
        except Exception as e:  # noqa: BLE001
            self._finish(job.job_id, JobStatus.FAILED, error=ErrorInfo(code="dispatch_failed", message=str(e)[:300]))
            raise GatewayError("could not queue the job", code="dispatch_failed", retryable=True) from e
        return job, True

    def get(self, p: Principal, job_id: str) -> Job:
        job = self.store.get_job(job_id)
        if job is None or (job.tenant != p.tenant and not p.is_admin):
            raise NotFoundError(f"job {job_id} not found")
        if job.user_scoped and (job.tenant, job.subject) != (p.tenant, p.subject):
            raise NotFoundError(f"job {job_id} not found")  # personal data: not even for colleagues or admins
        return job

    def cancel(self, p: Principal, job_id: str) -> Job:
        job = self.get(p, job_id)
        if job.status in TERMINAL_STATES:
            return job
        updated = self.store.update_job(job_id, expect=ACTIVE, status=JobStatus.CANCELLED, finished_at=now(),
                                        message="cancelled by request")
        if updated is None:
            return self.get(p, job_id)
        if updated.runner == "fargate" and updated.runner_ref and self.launcher:
            try:
                self.launcher.stop(updated.runner_ref, "cancelled by request")
            except Exception as e:  # noqa: BLE001
                log_event(log, "stop_task failed", job_id=job_id, error=str(e))
        self._publish(updated)
        return updated

    def result(self, p: Principal, job_id: str, budget_tokens: int) -> tuple[NormalizedResult, int]:
        job = self.get(p, job_id)
        if job.status not in TERMINAL_STATES:
            raise ConflictError(f"job {job_id} is {job.status.value}; result not ready", retryable=True)
        if not job.result_key:
            res = NormalizedResult(ok=False, tool=job.tool_id,
                                   error=job.error or ErrorInfo(code=job.status.value.lower(), message=job.message))
            return res, 0
        data = self.blobs.get_bytes(job.result_key)
        if data is None:
            raise NotFoundError("job result expired (results are kept for a limited time)")
        res = NormalizedResult.model_validate_json(data)
        res.meta["job_id"] = job_id
        return fit_to_budget(res, self.counter, budget_tokens)

    # ------------------------------------------------------------------------------------------ worker side
    def choose_runner(self, job: Job) -> str:
        if self.launcher is None:
            return self.runner_kind
        tool = self.store.get_tool(job.tool_id)
        exp = expected_duration(tool, self.store.get_durations(job.tool_id)) if tool else None
        if exp is None or exp > self.s.lambda_job_max_s:
            return "fargate"  # unknown or long: never waste a Lambda attempt on it
        return self.runner_kind

    async def process(self, job_id: str) -> None:
        """Worker entry point (SQS-triggered Lambda or local thread)."""
        job = self.store.get_job(job_id)
        if job is None or job.status in TERMINAL_STATES:
            return
        if job.status is not JobStatus.QUEUED:
            return  # already dispatched or running: an SQS redelivery must not start it twice
        runner = self.choose_runner(job)
        if runner == "fargate" and self.launcher is not None:
            claimed = self.store.update_job(job_id, expect={JobStatus.QUEUED}, status=JobStatus.DISPATCHED,
                                            runner="fargate", message="starting container")
            if claimed is None:
                return
            try:
                arn = self.launcher.launch(job_id)
            except Exception as e:  # noqa: BLE001
                self._finish(job_id, JobStatus.FAILED,
                             error=ErrorInfo(code="launch_failed", message=str(e)[:300], retryable=True))
                return
            self.store.update_job(job_id, expect={JobStatus.DISPATCHED, JobStatus.RUNNING}, runner_ref=arn)
            return
        budget = self.s.lambda_job_max_s if runner == "lambda" else None
        await self.execute(job_id, runner=runner, time_budget_s=budget)

    async def execute(self, job_id: str, runner: str, time_budget_s: float | None = None) -> Job | None:
        job = self.store.update_job(job_id, expect={JobStatus.QUEUED, JobStatus.DISPATCHED},
                                    status=JobStatus.RUNNING, runner=runner, started_at=now(), heartbeat_at=now(),
                                    attempt=(self.store.get_job(job_id) or Job(tenant="", subject="", tool_id="")
                                             ).attempt + 1, message="running")
        if job is None:
            return None
        server, _, tool_name = job.tool_id.partition(".")
        limit = job.max_runtime_s if time_budget_s is None else min(job.max_runtime_s, time_budget_s)
        cancelled = {"flag": False}
        outcome: dict[str, Any] = {}

        async def heartbeat(scope: anyio.CancelScope) -> None:
            while True:
                await anyio.sleep(self.s.heartbeat_s)
                cur = self.store.update_job(job_id, expect={JobStatus.RUNNING}, heartbeat_at=now())
                if cur is None:  # cancelled (or otherwise finished) elsewhere
                    cancelled["flag"] = True
                    scope.cancel()
                    return

        last_progress = {"t": 0.0}

        async def on_progress(progress: float, total: float | None, message: str | None) -> None:
            if time.time() - last_progress["t"] < 5:
                return
            last_progress["t"] = time.time()
            frac = progress / total if total else None
            self.store.update_job(job_id, expect={JobStatus.RUNNING}, progress=frac,
                                  message=(message or "running")[:200], heartbeat_at=now())

        started = time.time()
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(heartbeat, tg.cancel_scope)
                outcome["result"] = await self.upstreams.call_tool(server, tool_name, job.arguments, timeout_s=limit,
                                                                   retry_safe=job.read_only, progress=on_progress,
                                                                   user=User(job.tenant, job.subject))
                tg.cancel_scope.cancel()
        except UpstreamTimeoutError:
            self.store.record_duration(job.tool_id, limit)
            msg = f"exceeded max runtime of {int(limit)}s"
            if time_budget_s is not None and limit < job.max_runtime_s:
                msg += " in the Lambda worker; the tool is now marked long-running and will run on Fargate next time"
            return self._finish(job_id, JobStatus.TIMED_OUT, error=ErrorInfo(code="timeout", message=msg))
        except GatewayError as e:
            return self._finish(job_id, JobStatus.FAILED, error=e.info())
        except Exception as e:  # noqa: BLE001
            log_event(log, "job crashed", job_id=job_id, error=repr(e)[:500])
            return self._finish(job_id, JobStatus.FAILED,
                                error=ErrorInfo(code="internal_error", message=type(e).__name__))
        if cancelled["flag"] or "result" not in outcome:
            return self.store.get_job(job_id)
        duration = time.time() - started
        self.store.record_duration(job.tool_id, duration)
        res = protect_result(normalize(job.tool_id, outcome["result"]), self.config.security.dlp)
        res.meta["duration_s"] = round(duration, 1)
        key = f"results/{job.tenant}/{job_id}.json"
        self.blobs.put_bytes(key, res.model_dump_json().encode(), "application/json")
        status = JobStatus.SUCCEEDED if res.ok else JobStatus.FAILED
        return self._finish(job_id, status, result_key=key, summary=summarize(res), error=res.error)

    # ------------------------------------------------------------------------------------------ sweeper
    def sweep(self) -> list[str]:
        """Detect crashed or stuck jobs. Run every few minutes (EventBridge schedule on AWS)."""
        changed = []
        t = now()
        for job in self.store.list_active_jobs():
            if job.status is JobStatus.RUNNING and job.heartbeat_at and t - job.heartbeat_at > self.s.stale_heartbeat_s:
                self._finish(job.job_id, JobStatus.INTERRUPTED, expect={JobStatus.RUNNING},
                             error=ErrorInfo(code="interrupted", message="worker stopped sending heartbeats",
                                             retryable=job.read_only))
                changed.append(job.job_id)
            elif job.status is JobStatus.RUNNING and job.started_at and \
                    t - job.started_at > job.max_runtime_s + 2 * self.s.heartbeat_s + 60:
                if job.runner_ref and self.launcher:
                    try:
                        self.launcher.stop(job.runner_ref, "max runtime exceeded")
                    except Exception as e:  # noqa: BLE001
                        log_event(log, "stop_task failed", job_id=job.job_id, error=str(e))
                self._finish(job.job_id, JobStatus.TIMED_OUT, expect={JobStatus.RUNNING},
                             error=ErrorInfo(code="timeout", message="max runtime exceeded"))
                changed.append(job.job_id)
            elif job.status in (JobStatus.QUEUED, JobStatus.DISPATCHED) and t - job.created_at > 900:
                self._finish(job.job_id, JobStatus.INTERRUPTED, expect={JobStatus.QUEUED, JobStatus.DISPATCHED},
                             error=ErrorInfo(code="not_started", message="job did not start within 15 minutes",
                                             retryable=True))
                changed.append(job.job_id)
        return changed

    def interrupt(self, job_id: str, reason: str) -> None:
        """Called by a Fargate task on SIGTERM so the job is never silently lost."""
        self._finish(job_id, JobStatus.INTERRUPTED, expect={JobStatus.RUNNING},
                     error=ErrorInfo(code="interrupted", message=reason[:200], retryable=True))

    # ------------------------------------------------------------------------------------------ helpers
    def _finish(self, job_id: str, status: JobStatus, *, expect: set[JobStatus] | None = None,
                result_key: str | None = None, summary: str = "", error: ErrorInfo | None = None) -> Job | None:
        fields: dict[str, Any] = {"status": status, "finished_at": now(), "message": status.value.lower()}
        if result_key:
            fields["result_key"] = result_key
        if summary:
            fields["result_summary"] = summary
        if error:
            fields["error"] = error
        if status is JobStatus.SUCCEEDED:
            fields["progress"] = 1.0
        job = self.store.update_job(job_id, expect=expect or ACTIVE, **fields)
        if job:
            self._publish(job)
        return job

    def _publish(self, job: Job) -> None:
        event = JobEvent(event=f"job.{job.status.value.lower()}", job_id=job.job_id, tenant=job.tenant,
                         tool=job.tool_id, status=job.status.value,
                         summary="" if job.user_scoped else job.result_summary,  # personal data stays in the gateway
                         duration_s=int(job.finished_at - job.started_at) if job.finished_at and job.started_at
                         else None, result_key=None if job.user_scoped else job.result_key,
                         callback_url=job.callback_url, error=job.error)
        try:
            self.notifier.publish(event)
        except Exception as e:  # noqa: BLE001 - notification failure must not fail the job
            log_event(log, "publish failed", job_id=job.job_id, error=str(e))
