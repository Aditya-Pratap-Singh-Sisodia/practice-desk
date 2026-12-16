"""Tenant- and workspace-scoped LRU + TTL caches on the search path:
1. Query-embedding cache: avoids re-embedding repeated questions for the same workspace & embed model.
2. Retrieval & assembled-context cache: keyed by
   sha256(firm_id | client_id | scope_doc_id | workspace_index_version | embed_model | chat_model | prompt_version | top_k | norm_query).
Because `workspace_index_version` bumps atomically whenever a document becomes Ready (or is deleted),
stale evidence is structurally impossible."""
from __future__ import annotations

import hashlib
import re
import threading
import time
from collections import OrderedDict
from typing import Any

from ..config import get_settings


def normalize_query(q: str) -> str:
    return re.sub(r"\s+", " ", (q or "").strip().lower())


def make_retrieval_cache_key(
    *,
    firm_id: str,
    client_id: str,
    scope_doc_id: str | None,
    index_version: int,
    embed_model: str,
    chat_model: str,
    prompt_version: str,
    top_k: int,
    query: str,
) -> str:
    raw = "|".join(
        [
            firm_id,
            client_id,
            scope_doc_id or "ALL",
            str(index_version),
            embed_model,
            chat_model,
            prompt_version,
            str(top_k),
            normalize_query(query),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def make_embed_cache_key(*, firm_id: str, client_id: str, embed_model: str, query: str) -> str:
    raw = "|".join([firm_id, client_id, embed_model, normalize_query(query)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ScopedLRUCache:
    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._store: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.bypasses = 0
        self.evictions = 0

    def _limits(self) -> tuple[int, int]:
        s = get_settings()
        return s.cache_max_entries, s.cache_ttl_s

    def get(self, key: str, bypass: bool = False) -> tuple[Any | None, str]:
        if bypass:
            with self._lock:
                self.bypasses += 1
            return None, "BYPASS"
        now = time.monotonic()
        _, ttl_s = self._limits()
        with self._lock:
            item = self._store.get(key)
            if item is None:
                self.misses += 1
                return None, "MISS"
            ts, value = item
            if now - ts > ttl_s:
                del self._store[key]
                self.misses += 1
                return None, "MISS"
            self._store.move_to_end(key)
            self.hits += 1
            return value, "HIT"

    def set(self, key: str, value: Any) -> None:
        max_entries, _ = self._limits()
        now = time.monotonic()
        with self._lock:
            self._store[key] = (now, value)
            self._store.move_to_end(key)
            while len(self._store) > max_entries:
                self._store.popitem(last=False)
                self.evictions += 1

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self.hits = 0
            self.misses = 0
            self.bypasses = 0
            self.evictions = 0

    def stats(self) -> dict[str, Any]:
        max_entries, ttl_s = self._limits()
        with self._lock:
            total = self.hits + self.misses
            return {
                "name": self.name,
                "entries": len(self._store),
                "max_entries": max_entries,
                "ttl_s": ttl_s,
                "hits": self.hits,
                "misses": self.misses,
                "bypasses": self.bypasses,
                "evictions": self.evictions,
                "hit_rate": round(self.hits / total, 3) if total else 0.0,
            }


retrieval_cache = ScopedLRUCache("retrieval_context")
query_embed_cache = ScopedLRUCache("query_embedding")
