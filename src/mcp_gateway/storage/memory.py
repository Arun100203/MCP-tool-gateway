"""In-memory Store and filesystem BlobStore for local development and tests."""

from __future__ import annotations

import hashlib
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from mcp_gateway.models import TERMINAL_STATES, ApiKeyRecord, Job, JobStatus, ToolRecord

_MAX_DURATIONS = 50


class MemoryStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tools: dict[str, ToolRecord] = {}
        self._jobs: dict[str, Job] = {}
        self._idem: dict[str, tuple[str, float]] = {}
        self._keys: dict[str, ApiKeyRecord] = {}
        self._creds: dict[tuple[str, str], str] = {}
        self._usage: dict[tuple[str, str], dict[str, int]] = defaultdict(dict)
        self._cache: dict[str, tuple[str, float]] = {}
        self._windows: dict[str, tuple[int, float]] = {}
        self._durations: dict[str, list[float]] = defaultdict(list)

    # Registry
    def put_tools(self, tools: list[ToolRecord]) -> None:
        with self._lock:
            for t in tools:
                self._tools[t.id] = t.model_copy(deep=True)

    def delete_tools(self, tool_ids: list[str]) -> None:
        with self._lock:
            for tid in tool_ids:
                self._tools.pop(tid, None)

    def get_tool(self, tool_id: str) -> ToolRecord | None:
        with self._lock:
            t = self._tools.get(tool_id)
            return t.model_copy(deep=True) if t else None

    def list_tools(self) -> list[ToolRecord]:
        with self._lock:
            return [t.model_copy(deep=True) for t in sorted(self._tools.values(), key=lambda t: t.id)]

    # Jobs
    def create_job(self, job: Job) -> None:
        with self._lock:
            if job.job_id in self._jobs:
                raise ValueError(f"job {job.job_id} exists")
            self._jobs[job.job_id] = job.model_copy(deep=True)

    def get_job(self, job_id: str) -> Job | None:
        with self._lock:
            j = self._jobs.get(job_id)
            return j.model_copy(deep=True) if j else None

    def update_job(self, job_id: str, expect: set[JobStatus] | None = None, **fields: Any) -> Job | None:
        with self._lock:
            j = self._jobs.get(job_id)
            if j is None or (expect is not None and j.status not in expect):
                return None
            updated = j.model_copy(update=fields, deep=True)
            updated = Job.model_validate(updated.model_dump())
            self._jobs[job_id] = updated
            return updated.model_copy(deep=True)

    def claim_idempotency(self, tenant: str, key: str, job_id: str, ttl_s: int) -> str | None:
        k = f"{tenant}#{key}"
        with self._lock:
            cur = self._idem.get(k)
            if cur and cur[1] > time.time():
                return cur[0]
            self._idem[k] = (job_id, time.time() + ttl_s)
            return None

    def list_active_jobs(self) -> list[Job]:
        with self._lock:
            return [j.model_copy(deep=True) for j in self._jobs.values() if j.status not in TERMINAL_STATES]

    def list_jobs(self, tenant: str, limit: int = 20) -> list[Job]:
        with self._lock:
            jobs = [j for j in self._jobs.values() if j.tenant == tenant]
            jobs.sort(key=lambda j: j.created_at, reverse=True)
            return [j.model_copy(deep=True) for j in jobs[:limit]]

    # API keys
    def put_key(self, rec: ApiKeyRecord) -> None:
        with self._lock:
            self._keys[rec.key_id] = rec.model_copy()

    def get_key(self, key_id: str) -> ApiKeyRecord | None:
        with self._lock:
            r = self._keys.get(key_id)
            return r.model_copy() if r else None

    def list_keys(self, tenant: str | None = None) -> list[ApiKeyRecord]:
        with self._lock:
            return [r.model_copy() for r in self._keys.values() if tenant is None or r.tenant == tenant]

    # People's own upstream credentials (already encrypted)
    def get_credential(self, owner: str, server: str) -> str | None:
        with self._lock:
            return self._creds.get((owner, server))

    def put_credential(self, owner: str, server: str, blob: str, replaces: str | None = None) -> bool:
        with self._lock:
            if replaces is not None and self._creds.get((owner, server)) != replaces:
                return False
            self._creds[(owner, server)] = blob
            return True

    def delete_credential(self, owner: str, server: str) -> bool:
        with self._lock:
            return self._creds.pop((owner, server), None) is not None

    def list_credentials(self, owner: str) -> list[str]:
        with self._lock:
            return sorted(s for o, s in self._creds if o == owner)

    # Usage
    def add_usage(self, tenant: str, day: str, counters: dict[str, int]) -> None:
        with self._lock:
            bucket = self._usage[(tenant, day)]
            for k, v in counters.items():
                bucket[k] = bucket.get(k, 0) + int(v)

    def get_usage(self, tenant: str | None, days: list[str]) -> list[dict[str, Any]]:
        with self._lock:
            out = []
            for (t, d), counters in self._usage.items():
                if d in days and (tenant is None or t == tenant):
                    out.append({"tenant": t, "day": d, **counters})
            return sorted(out, key=lambda r: (r["day"], r["tenant"]))

    # Cache / windows / stats
    def cache_get(self, key: str) -> str | None:
        with self._lock:
            v = self._cache.get(key)
            if not v:
                return None
            if v[1] < time.time():
                self._cache.pop(key, None)
                return None
            return v[0]

    def cache_pop(self, key: str) -> str | None:
        with self._lock:
            value = self.cache_get(key)
            self._cache.pop(key, None)
            return value

    def cache_put(self, key: str, value: str, ttl_s: int) -> None:
        with self._lock:
            if len(self._cache) > 10_000:
                now = time.time()
                for k in [k for k, (_, exp) in self._cache.items() if exp < now]:
                    self._cache.pop(k, None)
            self._cache[key] = (value, time.time() + ttl_s)

    def incr_window(self, key: str, ttl_s: int) -> int:
        with self._lock:
            count, exp = self._windows.get(key, (0, 0.0))
            if exp < time.time():
                count, exp = 0, time.time() + ttl_s
            count += 1
            self._windows[key] = (count, exp)
            return count

    def record_duration(self, tool_id: str, seconds: float) -> None:
        with self._lock:
            d = self._durations[tool_id]
            d.append(float(seconds))
            del d[:-_MAX_DURATIONS]

    def get_durations(self, tool_id: str) -> list[float]:
        with self._lock:
            return list(self._durations.get(tool_id, []))


class LocalBlobStore:
    """Filesystem blob store. Keys are relative paths under `root`."""

    def __init__(self, root: str | Path = ".data/blobs") -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if not str(p).startswith(str(self.root.resolve())):
            raise ValueError("invalid blob key")
        return p

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(p)

    def get_bytes(self, key: str) -> bytes | None:
        p = self._path(key)
        return p.read_bytes() if p.exists() else None

    def etag(self, key: str) -> str | None:
        data = self.get_bytes(key)
        return hashlib.md5(data, usedforsecurity=False).hexdigest() if data is not None else None

    def presign(self, key: str, expires_s: int = 900) -> str | None:
        p = self._path(key)
        return p.as_uri() if p.exists() else None
