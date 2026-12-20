"""Resolve secret references: "env:NAME", "ssm:/param/path" (SecureString, decrypted) or a literal value."""

from __future__ import annotations

import os
import threading
import time

_TTL = 300.0


class SecretResolver:
    def __init__(self, region: str | None = None) -> None:
        self.region = region or os.environ.get("AWS_REGION", "us-east-1")
        self._cache: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()
        self._ssm = None

    def resolve(self, ref: str | None) -> str:
        if not ref:
            return ""
        if ref.startswith("env:"):
            return os.environ.get(ref[4:], "")
        if ref.startswith("ssm:"):
            return self._ssm_get(ref[4:])
        return ref

    def resolve_map(self, values: dict[str, str]) -> dict[str, str]:
        return {k: self.resolve(v) for k, v in values.items()}

    def _ssm_get(self, name: str) -> str:
        with self._lock:
            hit = self._cache.get(name)
            if hit and hit[1] > time.time():
                return hit[0]
            if self._ssm is None:
                import boto3

                self._ssm = boto3.client("ssm", region_name=self.region)
            value = self._ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
            self._cache[name] = (value, time.time() + _TTL)
            return value
