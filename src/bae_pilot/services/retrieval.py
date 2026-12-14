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
        self._pending = deque()
        self._worker = None

    async def close(self):
        if self._worker:
            await self._worker
        self._cache.clear()

    async def _flush(self):
        # Only one inference runs at a time. Waiting for the same encoder
        # consumes no executor threads. A caller timeout only cancels its page.
        while self._pending:
            # Coalesce results arriving on separate pool connections.
            await asyncio.sleep(0.001)
            batch = []
            missing = {}
            for _ in range(min(4, len(self._pending))):
                future, texts = self._pending.popleft()
                if future.cancelled():
                    continue
                batch.append((future, texts))
                missing.update((k, v) for k, v in texts.items() if k not in self._cache)
            try:
                if missing:
                    vectors = await asyncio.to_thread(self.encoder.encode, list(missing.values()))
                    self._cache.update(zip(missing, vectors, strict=True))
                for future, texts in batch:
                    if future.cancelled():
                        continue
                    future.set_result([self._cache[key] for key in texts])
            except Exception:
                for future, _ in batch:
                    if not future.done():
                        future.set_exception(AppError("semantic_inference_failed", 503))
            finally:
                while len(self._cache) > 8192:
                    self._cache.popitem(last=False)

    async def _vectors(self, scope, texts):
        # The cache holds only opaque per-conversation keys and local vectors.
        keys = [(scope, sha256(text.encode()).digest()) for text in texts]
        vectors = {}
        missing = {}
        for key, text in zip(keys, texts, strict=True):
            if key in self._cache:
                self._cache.move_to_end(key)
                vectors[key] = self._cache[key]
            else:
                missing[key] = text
        if missing:
            if len(self._pending) >= 64:
                raise AppError("semantic_queue_full", 503)
            future = asyncio.get_running_loop().create_future()
            self._pending.append((future, missing))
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
        encoded = iter(await self._vectors(scope, texts))
        query = next(encoded)
        scores = {}
        for row in rows:
            topic, detail = next(encoded), next(encoded)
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
                return {}
            top.update(batch)
            top = dict(nlargest(16, top.items(), key=lambda pair: pair[1]))
            before = rows[-1]["memory_id"]
            if len(rows) < 64:
                break
        return top
