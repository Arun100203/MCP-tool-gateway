"""Core data models shared by every layer."""

from __future__ import annotations

import time
import uuid
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


def now() -> float:
    return time.time()


class ToolRecord(BaseModel):
    """One upstream tool as stored in the central registry."""

    id: str  # "<server>.<tool>"
    server: str
    name: str
    title: str | None = None
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    output_schema: dict[str, Any] | None = None
    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False
    tags: list[str] = Field(default_factory=list)
    search_hints: str = ""  # from the gateway config: indexed for search, never shown to the agent
    schema_hash: str = ""
    approved_hash: str = ""  # hash an admin (or first sync) approved; differs => schema drift
    quarantined: bool = False
    quarantine_reason: str = ""
    tokens_full: int = 0  # tokens this tool costs when exposed directly to an LLM
    tokens_card: int = 0  # tokens of its search card
    expected_duration_s: float | None = None
    max_runtime_s: float | None = None
    disabled: bool = False
    updated_at: float = Field(default_factory=now)

    def card(self) -> dict[str, Any]:
        """Compact search result entry (what the agent sees from `search`)."""
        first = self.description.split("\n", 1)[0].strip()
        if len(first) > 180:
            first = first[:177].rstrip() + "..."
        card: dict[str, Any] = {"tool": self.id, "desc": first}
        flags = []
        if self.read_only:
            flags.append("read_only")
        if self.destructive:
            flags.append("destructive")
        if self.expected_duration_s and self.expected_duration_s > 20:
            flags.append("long_running")
        if flags:
            card["flags"] = flags
        return card


class Principal(BaseModel):
    subject: str
    tenant: str = "default"
    roles: list[str] = Field(default_factory=lambda: ["default"])
    key_id: str | None = None
    auth_method: str = "none"

    @property
    def is_admin(self) -> bool:
        return "admin" in self.roles


class ErrorInfo(BaseModel):
    code: str
    message: str
    retryable: bool = False


class NormalizedResult(BaseModel):
    """The single response envelope every upstream result is converted into."""

    ok: bool
    tool: str
    content: list[dict[str, Any]] = Field(default_factory=list)
    structured: Any = None
    error: ErrorInfo | None = None
    meta: dict[str, Any] = Field(default_factory=dict)

    def to_agent(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": self.ok, "tool": self.tool}
        if self.structured is not None:
            out["structured"] = self.structured
        if self.content:
            out["content"] = self.content
        if self.error:
            out["error"] = self.error.model_dump()
        if self.meta:
            out["meta"] = self.meta
        return out


class JobStatus(StrEnum):
    QUEUED = "QUEUED"
    DISPATCHED = "DISPATCHED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"
    INTERRUPTED = "INTERRUPTED"

    @property
    def terminal(self) -> bool:
        return self in TERMINAL_STATES


TERMINAL_STATES = {
    JobStatus.SUCCEEDED,
    JobStatus.FAILED,
    JobStatus.CANCELLED,
    JobStatus.TIMED_OUT,
    JobStatus.INTERRUPTED,
}


class Job(BaseModel):
    job_id: str = Field(default_factory=lambda: "j_" + uuid.uuid4().hex[:20])
    tenant: str
    subject: str
    tool_id: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    status: JobStatus = JobStatus.QUEUED
    runner: str = ""  # lambda | fargate | local
    runner_ref: str = ""  # e.g. ECS task ARN
    created_at: float = Field(default_factory=now)
    started_at: float | None = None
    finished_at: float | None = None
    heartbeat_at: float | None = None
    progress: float | None = None
    message: str = ""
    eta_s: float | None = None
    max_runtime_s: float = 3600.0
    idempotency_key: str | None = None
    callback_url: str | None = None
    result_key: str | None = None
    result_summary: str = ""
    error: ErrorInfo | None = None
    attempt: int = 0
    read_only: bool = False
    user_scoped: bool = False  # ran with the submitter's own credential: only the submitter may see it

    def public(self) -> dict[str, Any]:
        """What the agent sees from `job status` (kept tiny on purpose)."""
        out: dict[str, Any] = {"job_id": self.job_id, "status": self.status.value, "tool": self.tool_id}
        if self.progress is not None:
            out["progress"] = round(self.progress, 2)
        if self.message:
            out["message"] = self.message[:200]
        if not self.status.terminal:
            eta = self.remaining_eta()
            if eta is not None:
                out["eta_s"] = int(eta)
            out["poll_after_s"] = self.poll_after()
        else:
            if self.result_summary:
                out["summary"] = self.result_summary
            if self.error:
                out["error"] = self.error.model_dump()
            if self.started_at and self.finished_at:
                out["duration_s"] = int(self.finished_at - self.started_at)
        return out

    def remaining_eta(self) -> float | None:
        if self.eta_s is None:
            return None
        start = self.started_at or self.created_at
        return max(0.0, self.eta_s - (now() - start))

    def poll_after(self) -> int:
        """Backoff hint so agents poll rarely: ~1/3 of the remaining ETA, clamped to [15s, 600s]."""
        eta = self.remaining_eta()
        if eta is None:
            elapsed = now() - self.created_at
            return int(min(600, max(15, elapsed / 2 or 15)))
        return int(min(600, max(15, eta / 3)))


class JobEvent(BaseModel):
    event: str  # job.succeeded | job.failed | job.timed_out | job.cancelled | job.interrupted
    job_id: str
    tenant: str
    tool: str
    status: str
    summary: str = ""
    duration_s: int | None = None
    result_key: str | None = None
    callback_url: str | None = None
    error: ErrorInfo | None = None
    ts: float = Field(default_factory=now)


class ApiKeyRecord(BaseModel):
    key_id: str
    key_hash: str
    tenant: str
    subject: str
    roles: list[str] = Field(default_factory=lambda: ["default"])
    created_at: float = Field(default_factory=now)
    expires_at: float | None = None
    disabled: bool = False
    description: str = ""


class SyncReport(BaseModel):
    servers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    total_tools: int = 0
    embedded: int = 0
    reused_embeddings: int = 0
    quarantined: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    duration_s: float = 0.0
