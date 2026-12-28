"""In-memory hybrid tool index: exact cosine similarity + BM25, merged by Reciprocal Rank Fusion.

The registry is small (hundreds to tens of thousands of tools), so exact search over a float32 matrix is faster and
more accurate than an approximate vector database. The index is serialized to a single compressed file stored in S3
(or on local disk) and loaded once per Lambda container.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from mcp_gateway.models import ToolRecord
from mcp_gateway.search.embeddings import Embedder, tokenize
from mcp_gateway.search.intent import ACTION_WORDS, agreement, query_action, tool_action

RRF_K = 60
W_VECTOR = 1.0
W_BM25 = 0.8
W_NAME = 0.6
VERB_NAME_WEIGHT = 0.3  # a shared verb counts half as much as a shared noun in name overlap
W_ACTION = 0.5  # query intent (list/get/create/...) agrees with the tool's leading verb


def tool_text(t: ToolRecord) -> str:
    """The text that represents a tool for embedding and keyword search."""
    parts = [t.name.replace("_", " "), f"({t.server})"]
    if t.title:
        parts.append(t.title)
    parts.append(t.description)
    if t.search_hints:
        parts.append(f"Use for: {t.search_hints}")
    props = (t.input_schema or {}).get("properties") or {}
    if props:
        params = []
        for pname, spec in list(props.items())[:25]:
            d = spec.get("description", "") if isinstance(spec, dict) else ""
            params.append(f"{pname}: {d[:120]}" if d else pname)
        parts.append("Parameters: " + "; ".join(params))
    if t.tags:
        parts.append("Tags: " + ", ".join(t.tags))
    return ". ".join(p for p in parts if p)


def index_hash(t: ToolRecord) -> str:
    """Changes whenever the indexed text may have changed, so that the tool is embedded again."""
    if not t.search_hints:
        return t.schema_hash
    return hashlib.sha256(f"{t.schema_hash}|{t.search_hints}".encode()).hexdigest()[:32]


@dataclass
class Hit:
    tool_id: str
    score: float  # fused, normalized to 0..1
    similarity: float  # raw cosine similarity of the vector match


@dataclass
class ToolIndex:
    embedder_id: str
    ids: list[str] = field(default_factory=list)
    hashes: list[str] = field(default_factory=list)
    vectors: np.ndarray = field(default_factory=lambda: np.zeros((0, 1), dtype=np.float32))
    doc_tokens: list[list[str]] = field(default_factory=list)
    name_tokens: list[set[str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._pos = {tid: i for i, tid in enumerate(self.ids)}
        self._actions = [tool_action(tid.split(".", 1)[-1]) for tid in self.ids]
        self._postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self._lens = np.array([len(d) for d in self.doc_tokens] or [0], dtype=np.float32)
        self._avgdl = float(self._lens.mean()) if self.doc_tokens else 1.0
        for i, toks in enumerate(self.doc_tokens):
            for term, tf in Counter(toks).items():
                self._postings[term].append((i, tf))
        n = max(1, len(self.ids))
        self._idf = {t: math.log(1 + (n - len(p) + 0.5) / (len(p) + 0.5)) for t, p in self._postings.items()}

    @property
    def size(self) -> int:
        return len(self.ids)

    # ------------------------------------------------------------------ build / persist
    @classmethod
    def build(cls, records: list[ToolRecord], embedder: Embedder, previous: ToolIndex | None = None
              ) -> tuple[ToolIndex, dict[str, int]]:
        """Build an index, re-using vectors from `previous` for tools whose schema and hints did not change."""
        records = [r for r in records if not r.disabled]
        reuse: dict[str, np.ndarray] = {}
        if previous is not None and previous.embedder_id == embedder.id:
            for tid, h, i in zip(previous.ids, previous.hashes, range(previous.size), strict=True):
                reuse[f"{tid}|{h}"] = previous.vectors[i]
        texts = [tool_text(r) for r in records]
        need = [i for i, r in enumerate(records) if f"{r.id}|{index_hash(r)}" not in reuse]
        need_set = set(need)
        fresh = embedder.embed([texts[i] for i in need]) if need else np.zeros((0, embedder.dim), np.float32)
        vecs = np.zeros((len(records), embedder.dim), dtype=np.float32)
        fi = 0
        for i, r in enumerate(records):
            key = f"{r.id}|{index_hash(r)}"
            if i not in need_set:
                vecs[i] = reuse[key]
            else:
                vecs[i] = fresh[fi]
                fi += 1
        idx = cls(
            embedder_id=embedder.id,
            ids=[r.id for r in records],
            hashes=[index_hash(r) for r in records],
            vectors=vecs,
            doc_tokens=[tokenize(t) for t in texts],
            name_tokens=[set(tokenize(r.name)) | {r.name.lower(), r.id.lower()} for r in records],
        )
        return idx, {"embedded": len(need), "reused": len(records) - len(need)}

    def to_bytes(self) -> bytes:
        buf = io.BytesIO()
        meta = {"embedder_id": self.embedder_id, "ids": self.ids, "hashes": self.hashes,
                "doc_tokens": self.doc_tokens, "name_tokens": [sorted(s) for s in self.name_tokens]}
        np.savez_compressed(buf, vectors=self.vectors, meta=np.frombuffer(json.dumps(meta).encode(), dtype=np.uint8))
        return buf.getvalue()

    @classmethod
    def from_bytes(cls, data: bytes) -> ToolIndex:
        with np.load(io.BytesIO(data), allow_pickle=False) as z:
            vectors = z["vectors"].astype(np.float32)
            meta: dict[str, Any] = json.loads(z["meta"].tobytes().decode())
        return cls(embedder_id=meta["embedder_id"], ids=meta["ids"], hashes=meta["hashes"], vectors=vectors,
                   doc_tokens=meta["doc_tokens"], name_tokens=[set(x) for x in meta["name_tokens"]])

    # ------------------------------------------------------------------ query
    def _bm25(self, q_tokens: list[str], k1: float = 1.2, b: float = 0.75) -> np.ndarray:
        scores = np.zeros(self.size, dtype=np.float32)
        for term in set(q_tokens):
            idf = self._idf.get(term)
            if idf is None:
                continue
            for i, tf in self._postings[term]:
                denom = tf + k1 * (1 - b + b * self._lens[i] / self._avgdl)
                scores[i] += idf * tf * (k1 + 1) / denom
        return scores

    def search(self, query_vec: np.ndarray, query: str, top_k: int = 5, allowed: set[str] | None = None,
               vector_scores: dict[str, float] | None = None) -> list[Hit]:
        """Rank tools for `query`. `vector_scores` lets an external vector DB (Qdrant) supply similarities."""
        if self.size == 0:
            return []
        mask = np.ones(self.size, dtype=bool)
        if allowed is not None:
            mask = np.array([tid in allowed for tid in self.ids], dtype=bool)
            if not mask.any():
                return []
        if vector_scores is not None:
            sims = np.array([vector_scores.get(tid, -1.0) for tid in self.ids], dtype=np.float32)
        else:
            sims = self.vectors @ query_vec.astype(np.float32)
        q_tokens = tokenize(query)
        bm = self._bm25(q_tokens)
        q_set = set(q_tokens) | {w.lower() for w in query.split()}

        cand = np.flatnonzero(mask)
        vec_rank = cand[np.argsort(-sims[cand], kind="stable")]
        fused: dict[int, float] = defaultdict(float)
        depth = min(len(cand), max(50, top_k * 10))
        for r, i in enumerate(vec_rank[:depth]):
            fused[int(i)] += W_VECTOR / (RRF_K + r + 1)
        bm_cand = cand[bm[cand] > 0]
        for r, i in enumerate(bm_cand[np.argsort(-bm[bm_cand], kind="stable")][:depth]):
            fused[int(i)] += W_BM25 / (RRF_K + r + 1)
        # Name overlap: shared nouns count fully, shared verbs only partly. Verbs are mainly scored by the
        # action-intent signal; at full weight "find the failing build" (find -> search) would favor every
        # search_* tool over list_workflow_runs.
        q_nouns = q_set - ACTION_WORDS
        q_verbs = q_set & ACTION_WORDS
        for i in cand:
            names = self.name_tokens[i]
            overlap = len(names & q_nouns) + VERB_NAME_WEIGHT * len(names & q_verbs)
            if overlap:
                fused[int(i)] += W_NAME * min(1.0, overlap / max(1, len(names) - 2)) / (RRF_K + 1)
        q_action = query_action(query)
        if q_action:
            for i in list(fused):
                fused[i] += W_ACTION * agreement(q_action, self._actions[i]) / (RRF_K + 1)
        best = (W_VECTOR + W_BM25 + W_NAME + (W_ACTION if q_action else 0.0)) / (RRF_K + 1)
        ranked = sorted(fused.items(), key=lambda kv: -kv[1])[:top_k]
        return [Hit(tool_id=self.ids[i], score=round(min(1.0, s / best), 4), similarity=round(float(sims[i]), 4))
                for i, s in ranked]

    def has(self, tool_id: str) -> bool:
        return tool_id in self._pos
