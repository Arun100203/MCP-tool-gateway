"""Structured JSON logging with secret redaction, audit events and CloudWatch EMF metrics."""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from typing import Any

_SECRET_KEYS = re.compile(r"(pass(word)?|secret|token(?!s)|api[_-]?key|authorization|cookie|credential|private)", re.I)
_SECRET_VALUES = [
    re.compile(r"mgw_[A-Za-z0-9]+_[A-Za-z0-9_-]{16,}"),  # gateway API keys
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),  # AWS access key ids
    re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?i)basic\s+[A-Za-z0-9+/=]{16,}"),
    re.compile(r"ATATT[A-Za-z0-9_=-]{16,}"),  # Atlassian
    re.compile(r"ya29\.[A-Za-z0-9._-]{16,}|GOCSPX-[A-Za-z0-9_-]{16,}|1//[A-Za-z0-9_-]{20,}"),  # Google
    re.compile(r"PMAK-[A-Za-z0-9-]{16,}|lin_api_[A-Za-z0-9]{16,}|sntry[a-z]_[A-Za-z0-9+/=_-]{16,}"),
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"),  # JWT
]


def redact_text(text: str) -> str:
    for pat in _SECRET_VALUES:
        text = pat.sub("***", text)
    return text


def redact(value: Any, depth: int = 0) -> Any:
    """Recursively mask secret-looking keys and values. Used for logs and audit records."""
    if depth > 6:
        return "…"
    if isinstance(value, dict):
        return {k: ("***" if _SECRET_KEYS.search(str(k)) else redact(v, depth + 1)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact(v, depth + 1) for v in value[:50]]
    if isinstance(value, str):
        return redact_text(value)[:2000]
    return value


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": round(record.created, 3),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            payload.update(redact(extra))
        if record.exc_info:
            payload["exc"] = redact_text(self.formatException(record.exc_info))[-4000:]
        return json.dumps(payload, default=str, separators=(",", ":"))


_configured = False


def configure_logging(level: str = "INFO") -> None:
    global _configured
    if _configured:
        return
    root = logging.getLogger()
    root.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(level.upper())
    for noisy in ("httpx", "httpx2", "botocore", "boto3", "urllib3", "mcp", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _configured = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def log_event(logger: logging.Logger, msg: str, level: int = logging.INFO, **fields: Any) -> None:
    logger.log(level, msg, extra={"fields": fields})


_audit = logging.getLogger("mcp_gateway.audit")


def audit(action: str, principal: Any, outcome: str, **fields: Any) -> None:
    """Audit trail of who did what. Argument values are never logged, only their keys."""
    rec = {
        "audit": True,
        "action": action,
        "outcome": outcome,
        "subject": getattr(principal, "subject", None),
        "tenant": getattr(principal, "tenant", None),
        "key_id": getattr(principal, "key_id", None),
    }
    rec.update(fields)
    _audit.info("audit", extra={"fields": rec})


def emit_emf(namespace: str, metrics: dict[str, float], dimensions: dict[str, str], enabled: bool) -> None:
    """CloudWatch Embedded Metric Format: one stdout line becomes metrics, no API calls needed."""
    if not enabled:
        return
    doc: dict[str, Any] = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": namespace,
                    "Dimensions": [list(dimensions.keys())],
                    "Metrics": [{"Name": k, "Unit": "Count"} for k in metrics],
                }
            ],
        }
    }
    doc.update(dimensions)
    doc.update(metrics)
    print(json.dumps(doc, separators=(",", ":")), flush=True)
