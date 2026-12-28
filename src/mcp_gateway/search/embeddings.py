"""Embedding providers.

- BedrockTitanEmbedder: production (Amazon Titan Text Embeddings v2, about $0.00002 per 1K tokens).
- FastEmbedEmbedder: optional local ONNX model (pip install fastembed), no network.
- HashingEmbedder: zero-dependency, deterministic feature-hashing embedder for local dev, tests and CI.
  It is lexical (with a small synonym table), not truly semantic: use Bedrock or fastembed in real deployments.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from typing import Protocol

import numpy as np

_WORD = re.compile(r"[a-z0-9]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

_SYNONYMS: dict[str, str] = {
    # "open" and "file" are deliberately absent: "open bugs", "README file" are not creation requests.
    "new": "create", "add": "create", "make": "create", "raise": "create",
    "remove": "delete", "drop": "delete", "erase": "delete", "destroy": "delete",
    "show": "get", "fetch": "get", "read": "get", "retrieve": "get", "view": "get", "lookup": "get",
    "find": "search", "query": "search", "look": "search",
    # "ticket" is not folded into "issue": trackers (Jira tickets) and code hosts (Git issues) must stay apart.
    "bug": "issue",
    "pr": "pull", "prs": "pull", "conversation": "thread", "codebase": "source", "wiki": "docs",
    "post": "send", "message": "send", "notify": "send", "dm": "send",
    "chat": "slack", "channel": "slack", "mail": "email", "inbox": "email",
    "meeting": "calendar", "event": "calendar", "schedule": "calendar",
    "pipeline": "workflow", "ci": "workflow", "build": "workflow", "job": "workflow",
    "table": "sql", "database": "sql", "db": "sql", "rows": "sql",
    "update": "edit", "modify": "edit", "change": "edit",
    "repo": "repository", "repos": "repository", "code": "source",
    "report": "export", "csv": "export", "download": "export",
}


_ABBREVIATIONS = {"pr": "pull request", "prs": "pull requests", "repo": "repository", "repos": "repositories"}
_ABBR = re.compile(r"\b(" + "|".join(_ABBREVIATIONS) + r")\b", re.I)


def expand_query(query: str) -> str:
    """Spell out abbreviations before embedding: the model places a bare "PRs" far from "pull requests"."""
    return _ABBR.sub(lambda m: _ABBREVIATIONS[m.group(1).lower()], query)


def _stem(w: str) -> str:
    """Tiny suffix stripper: issues/issue -> issue, queries -> query, labelled -> label, running -> run."""
    if len(w) <= 3:
        return w
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("sses", "shes", "ches", "xes", "zes")):
        return w[:-2]
    if w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    for suf in ("ing", "ed"):
        if w.endswith(suf) and len(w) > len(suf) + 2:
            base = w[: -len(suf)]
            if len(base) > 2 and base[-1] == base[-2] and base[-1] not in "aeiou":
                base = base[:-1]  # labelled -> label, running -> run
            return base
    return w


def tokenize(text: str) -> list[str]:
    text = _CAMEL.sub(" ", text).replace("_", " ").replace(".", " ").lower()
    out = []
    for w in _WORD.findall(text):
        w = _stem(w)
        out.append(_SYNONYMS.get(w, w))
    return out


class Embedder(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def dim(self) -> int: ...
    def embed(self, texts: list[str]) -> np.ndarray: ...


def _normalize(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (m / norms).astype(np.float32)


class HashingEmbedder:
    def __init__(self, dim: int = 512) -> None:
        self._dim = dim

    @property
    def id(self) -> str:
        return f"hashing-v1-{self._dim}"

    @property
    def dim(self) -> int:
        return self._dim

    def _bucket(self, feat: str) -> tuple[int, float]:
        h = int.from_bytes(hashlib.blake2b(feat.encode(), digest_size=8).digest(), "little")
        return h % self._dim, (1.0 if (h >> 63) & 1 else -1.0)

    def embed(self, texts: list[str]) -> np.ndarray:
        m = np.zeros((len(texts), self._dim), dtype=np.float32)
        for i, text in enumerate(texts):
            toks = tokenize(text)
            for t in toks:
                j, s = self._bucket("w:" + t)
                m[i, j] += s
            for a, b in zip(toks, toks[1:], strict=False):
                j, s = self._bucket(f"b:{a}_{b}")
                m[i, j] += 0.5 * s
            for t in toks:
                if len(t) >= 5:
                    for k in range(len(t) - 3):
                        j, s = self._bucket("c:" + t[k : k + 4])
                        m[i, j] += 0.15 * s
        return _normalize(m)


class BedrockTitanEmbedder:
    """Amazon Titan Text Embeddings v2. Dimensions 256, 512 or 1024; vectors come back normalized."""

    THROTTLE_WAIT_S = 180  # must stay below the sync Lambda's 300 s timeout

    def __init__(self, region: str, model_id: str = "amazon.titan-embed-text-v2:0", dim: int = 512,
                 max_workers: int = 8, cache_size: int = 2048) -> None:
        import boto3

        if dim not in (256, 512, 1024):
            raise ValueError("Titan v2 supports dimensions 256, 512, 1024")
        self._client = boto3.client("bedrock-runtime", region_name=region)
        self._model = model_id
        self._dim = dim
        self._pool = ThreadPoolExecutor(max_workers=max_workers)
        self._cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._cache_size = cache_size
        self._lock = Lock()

    @property
    def id(self) -> str:
        return f"bedrock:{self._model}:{self._dim}"

    @property
    def dim(self) -> int:
        return self._dim

    def _one(self, text: str) -> np.ndarray:
        key = hashlib.sha256(text.encode()).hexdigest()
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        body = json.dumps({"inputText": text[:20000], "dimensions": self._dim, "normalize": True})
        resp = self._client.invoke_model(modelId=self._model, body=body, contentType="application/json",
                                         accept="application/json")
        vec = np.asarray(json.loads(resp["body"].read())["embedding"], dtype=np.float32)
        with self._lock:
            self._cache[key] = vec
            if len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
        return vec

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self._dim), dtype=np.float32)
        # One text is a search query: fail fast and let the caller fall back. Several are a registry sync: wait.
        vecs = [self._one(texts[0])] if len(texts) == 1 else list(self._pool.map(self._one_patient, texts))
        return _normalize(np.vstack(vecs))

    def _one_patient(self, text: str) -> np.ndarray:
        """New AWS accounts allow only about 60 embeddings a minute, so a sync must wait out throttling."""
        from botocore.exceptions import ClientError

        give_up = time.monotonic() + self.THROTTLE_WAIT_S
        while True:
            try:
                return self._one(text)
            except ClientError as e:
                if e.response["Error"]["Code"] != "ThrottlingException" or time.monotonic() > give_up:
                    raise
                time.sleep(random.uniform(2, 6))


class FastEmbedEmbedder:
    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5") -> None:
        from fastembed import TextEmbedding  # optional dependency

        self._model = TextEmbedding(model_name=model_name)
        self._name = model_name
        self._dim = len(next(iter(self._model.embed(["probe"]))))

    @property
    def id(self) -> str:
        return f"fastembed:{self._name}"

    @property
    def dim(self) -> int:
        return self._dim

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self._dim), dtype=np.float32)
        return _normalize(np.vstack(list(self._model.embed(texts))))


def build_embedder(kind: str, *, dim: int, region: str, bedrock_model: str) -> Embedder:
    if kind == "bedrock":
        return BedrockTitanEmbedder(region=region, model_id=bedrock_model, dim=dim)
    if kind == "fastembed":
        return FastEmbedEmbedder()
    return HashingEmbedder(dim=dim)
