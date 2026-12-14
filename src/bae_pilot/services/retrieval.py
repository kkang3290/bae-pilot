"""Local semantic candidates for the same foreground and background memory search."""

import asyncio
import logging
import re
import threading
from collections import OrderedDict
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
        self._lock = threading.Lock()

    def _score_page(self, scope, text, query, rows):
        # This lock lives in the worker thread so cancelling an async caller
        # cannot race with a still-running inference on the same cache.
        with self._lock:
            pending = [] if query is not None else [text]
            missing = []
            for row in rows:
                key = (scope, row["memory_id"])
                if key not in self._cache:
                    missing.append(key)
                    detail = row["content"]
                    if row["quote"] not in detail:
                        detail += " " + row["quote"]
                    pending.extend((row["topic"], row["topic"] + " " + detail))
                else:
                    self._cache.move_to_end(key)
            if pending:
                encoded = iter(self.encoder.encode(pending))
                if query is None:
                    query = next(encoded)
                for key in missing:
                    self._cache[key] = next(encoded), next(encoded)
                while len(self._cache) > 4096:
                    self._cache.popitem(last=False)
            scores = {}
            for row in rows:
                memory_id = row["memory_id"]
                topic, detail = self._cache[scope, memory_id]
                content_score = float(query @ detail)
                # A concise topic can be closer to a paraphrase than a long quote.
                score = max(content_score, 0.65 * float(query @ topic) + 0.35 * content_score)
                if score >= 0.56:
                    scores[memory_id] = score
            return query, scores

    async def scores(self, store, key, text):
        query = None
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
                # Never time out the shared Postgres connection mid-statement.
                async with asyncio.timeout_at(deadline):
                    query, batch = await asyncio.to_thread(
                        self._score_page, key.scope, text, query, rows
                    )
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
