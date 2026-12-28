"""Index lifecycle (load / refresh / publish) and permission-aware hybrid retrieval with caching."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict

import numpy as np

from mcp_gateway.logging import get_logger, log_event
from mcp_gateway.search.embeddings import Embedder, expand_query
from mcp_gateway.search.index import Hit, ToolIndex
from mcp_gateway.storage.base import BlobStore, Store

INDEX_KEY = "index/tool-index.npz"
log = get_logger(__name__)


class QdrantMirror:
    """Optional external vector DB (Qdrant Cloud free tier or a local container).

    The in-memory index stays the source of truth and the fallback: if Qdrant is unreachable, search keeps working.
    """

    def __init__(self, url: str, api_key: str | None, collection: str, dim: int) -> None:
        from qdrant_client import QdrantClient  # optional dependency
        from qdrant_client.models import Distance, VectorParams

        self.client = QdrantClient(url=url, api_key=api_key, timeout=3)
        self.collection = collection
        if not self.client.collection_exists(collection):
            self.client.create_collection(collection, vectors_config=VectorParams(size=dim, distance=Distance.COSINE))

    @staticmethod
    def _pid(tool_id: str) -> int:
        return int.from_bytes(hashlib.blake2b(tool_id.encode(), digest_size=8).digest(), "little") >> 1

    def sync(self, index: ToolIndex) -> None:
        from qdrant_client.models import PointStruct

        points = [PointStruct(id=self._pid(tid), vector=index.vectors[i].tolist(), payload={"tool_id": tid})
                  for i, tid in enumerate(index.ids)]
        if points:
            self.client.upsert(self.collection, points=points)

    def scores(self, query_vec: np.ndarray, limit: int) -> dict[str, float]:
        res = self.client.query_points(self.collection, query=query_vec.tolist(), limit=limit, with_payload=True)
        return {p.payload["tool_id"]: float(p.score) for p in res.points if p.payload}


class IndexManager:
    def __init__(self, embedder: Embedder, blobs: BlobStore, store: Store, refresh_s: int = 60,
                 qdrant: QdrantMirror | None = None) -> None:
        self.embedder = embedder
        self.blobs = blobs
        self.store = store
        self.refresh_s = refresh_s
        self.qdrant = qdrant
        self._index: ToolIndex | None = None
        self._etag: str | None = None
        self._checked = 0.0
        self._lock = threading.Lock()
        self._qcache: OrderedDict[str, np.ndarray] = OrderedDict()

    # ------------------------------------------------------------------ lifecycle
    def current(self) -> ToolIndex:
        now = time.time()
        if self._index is None or now - self._checked > self.refresh_s:
            with self._lock:
                if self._index is None or now - self._checked > self.refresh_s:
                    self._checked = now
                    etag = self.blobs.etag(INDEX_KEY)
                    if etag and etag != self._etag:
                        data = self.blobs.get_bytes(INDEX_KEY)
                        if data:
                            idx = ToolIndex.from_bytes(data)
                            if idx.embedder_id != self.embedder.id:
                                log_event(log, "index embedder mismatch; rebuild with `mcp-gateway sync`",
                                          index=idx.embedder_id, embedder=self.embedder.id)
                            self._index, self._etag = idx, etag
                    if self._index is None:
                        self._index = ToolIndex(embedder_id=self.embedder.id)
        return self._index

    def publish(self, index: ToolIndex) -> None:
        self.blobs.put_bytes(INDEX_KEY, index.to_bytes())
        with self._lock:
            self._index, self._etag, self._checked = index, self.blobs.etag(INDEX_KEY), time.time()
        if self.qdrant:
            try:
                self.qdrant.sync(index)
            except Exception as e:  # noqa: BLE001 - external DB is optional
                log_event(log, "qdrant sync failed; using in-memory vectors", error=str(e))

    # ------------------------------------------------------------------ query
    def _embed_query(self, query: str) -> np.ndarray:
        query = expand_query(query)
        key = hashlib.sha256(f"{self.embedder.id}|{query}".encode()).hexdigest()[:32]
        if key in self._qcache:
            self._qcache.move_to_end(key)
            return self._qcache[key]
        cached = self.store.cache_get(f"qemb:{key}")
        if cached:
            vec = np.asarray(json.loads(cached), dtype=np.float32)
        else:
            vec = self.embedder.embed([query])[0]
            self.store.cache_put(f"qemb:{key}", json.dumps([round(float(x), 5) for x in vec]), ttl_s=7 * 86400)
        self._qcache[key] = vec
        if len(self._qcache) > 1024:
            self._qcache.popitem(last=False)
        return vec

    def search(self, query: str, top_k: int, allowed: set[str] | None) -> list[Hit]:
        index = self.current()
        if index.size == 0:
            return []
        qvec = self._embed_query(query)
        vector_scores = None
        if self.qdrant:
            try:
                vector_scores = self.qdrant.scores(qvec, limit=max(50, top_k * 10))
            except Exception as e:  # noqa: BLE001
                log_event(log, "qdrant query failed; falling back to in-memory search", error=str(e))
        return index.search(qvec, query, top_k=top_k, allowed=allowed, vector_scores=vector_scores)
