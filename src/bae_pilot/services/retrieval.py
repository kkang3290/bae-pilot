"""Local semantic candidates for the same foreground and background memory search."""

import asyncio
import logging
import re
from collections import OrderedDict, deque
from hashlib import sha256
from heapq import nlargest

from bae_pilot.domain import AppError

logger = logging.getLogger(__name__)


def _query(text):
    # Only normalize the retrieval copy. Preserve who/what/negation in the dialog.
    text = text.strip()[:1024]
    short = re.sub(r"^(?:你)?(?:还)?记得(?:我们|咱们|咱俩)?", "", text)
    return re.sub(r"(?:的时候)?(?:吗|呢)?[?？。！!]*$", "", short).strip() or text


class SemanticSearch:
    def __init__(self, encoder, *, required, timeout=2.0):
        self.encoder = encoder
        self.required = required
        self.timeout = timeout
        self._cache = OrderedDict()
        self._query_cache = OrderedDict()
        self._pending = deque()
        self._worker = None

    async def close(self):
        if self._worker:
            await self._worker
        self._cache.clear()
        self._query_cache.clear()

    def _lookup(self, key, is_query):
        cache = self._query_cache if is_query else self._cache
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        other = self._cache if is_query else self._query_cache
        if key in other:
            other.move_to_end(key)
            return other[key]
        return None

    async def _flush(self):
        # Only one inference runs at a time. Waiting for the same encoder
        # consumes no executor threads. A caller timeout only cancels its page.
        while self._pending:
            # Coalesce results arriving on separate pool connections.
            await asyncio.sleep(0.001)
            batch = []
            missing = {}
            memory_keys = set()
            query_keys = set()
            for _ in range(min(4, len(self._pending))):
                future, texts, req_query_keys = self._pending.popleft()
                if future.cancelled():
                    continue
                batch.append((future, texts, req_query_keys))
                for key, text in texts.items():
                    if key in req_query_keys:
                        query_keys.add(key)
                    else:
                        memory_keys.add(key)
                    if key not in self._cache and key not in self._query_cache:
                        missing[key] = text
            try:
                if missing:
                    vectors = await asyncio.to_thread(self.encoder.encode, list(missing.values()))
                    for key, vector in zip(missing, vectors, strict=True):
                        if key in memory_keys:
                            self._cache[key] = vector
                            self._cache.move_to_end(key)
                        if key in query_keys:
                            self._query_cache[key] = vector
                            self._query_cache.move_to_end(key)
                for future, texts, req_query_keys in batch:
                    if future.cancelled():
                        continue
                    future.set_result(
                        [
                            self._query_cache[key]
                            if key in req_query_keys and key in self._query_cache
                            else self._cache[key]
                            for key in texts
                        ]
                    )
            except Exception:
                for future, _, _ in batch:
                    if not future.done():
                        future.set_exception(AppError("semantic_inference_failed", 503))
            finally:
                while len(self._cache) > 8192:
                    self._cache.popitem(last=False)
                while len(self._query_cache) > 256:
                    self._query_cache.popitem(last=False)

    async def _vectors(self, scope, texts, *, query_keys=frozenset()):
        # Keep short-lived query vectors separate from long-lived memory vectors.
        keys = [(scope, sha256(text.encode()).digest()) for text in texts]
        vectors = {}
        missing = {}
        for key, text in zip(keys, texts, strict=True):
            cached = self._lookup(key, key in query_keys)
            if cached is not None:
                vectors[key] = cached
            else:
                missing[key] = text
        if missing:
            if len(self._pending) >= 64:
                raise AppError("semantic_queue_full", 503)
            future = asyncio.get_running_loop().create_future()
            self._pending.append((future, missing, query_keys))
            if self._worker is None or self._worker.done():
                self._worker = asyncio.create_task(self._flush(), name="baepilot-semantic")
            vectors.update(zip(missing, await future, strict=True))
        return [vectors[key] for key in keys]

    async def _score_page(self, scope, text, rows):
        texts = [text]
        for row in rows:
            detail = row["content"]
            if row["quote"] not in detail:
                detail += " " + row["quote"]
            texts.extend((row["topic"], row["topic"] + " " + detail))
        query_key = (scope, sha256(text.encode()).digest())
        encoded = await self._vectors(scope, texts, query_keys=frozenset({query_key}))
        query = encoded[0]
        if rows and hasattr(query, "ndim"):
            import numpy as np

            topics = np.stack(encoded[1::2])
            details = np.stack(encoded[2::2])
            topic_scores = topics @ query
            detail_scores = details @ query
            blended = np.maximum(detail_scores, 0.65 * topic_scores + 0.35 * detail_scores)
            return {
                row["memory_id"]: float(score)
                for row, score in zip(rows, blended, strict=True)
                if score >= 0.56
            }
        it = iter(encoded[1:])
        scores = {}
        for row in rows:
            topic, detail = next(it), next(it)
            content_score = float(query @ detail)
            score = max(content_score, 0.65 * float(query @ topic) + 0.35 * content_score)
            if score >= 0.56:
                scores[row["memory_id"]] = score
        return scores

    async def scores(self, store, key, text):
        before = None
        top = {}
        text = _query(text)
        if not text:
            return top
        deadline = asyncio.get_running_loop().time() + self.timeout
        while True:
            rows = await store.semantic_page(key, before, limit=64)
            if not rows:
                break
            try:
                async with asyncio.timeout_at(deadline):
                    batch = await self._score_page(key.scope, text, rows)
            except Exception:
                if self.required:
                    raise AppError("semantic_inference_failed", 503) from None
                logger.warning(
                    "semantic_fallback", extra={"error_code": "semantic_inference_failed"}
                )
                return top
            top.update(batch)
            top = dict(nlargest(16, top.items(), key=lambda pair: pair[1]))
            before = rows[-1]["memory_id"]
            if len(rows) < 64:
                break
        return top
