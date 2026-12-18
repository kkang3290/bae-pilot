"""Application lifecycle, turn preparation and durable job execution."""

import asyncio
import logging
import time

from bae_pilot import response_patterns, writing_style
from bae_pilot.agents.graph import ConversationGraph
from bae_pilot.connectors.base import Connector
from bae_pilot.connectors.mock import MockConnector
from bae_pilot.connectors.registry import Platforms
from bae_pilot.domain import AppError, ConversationKey
from bae_pilot.models.context import asks_for_recap
from bae_pilot.models.fake import FakeProvider
from bae_pilot.models.semantic import load_encoder
from bae_pilot.profile import for_turn
from bae_pilot.services.dispatch import DispatchService
from bae_pilot.services.ingestion import IngestionService
from bae_pilot.services.memory import MemoryService
from bae_pilot.services.retrieval import SemanticSearch
from bae_pilot.services.scheduler import Scheduler
from bae_pilot.storage.repositories import Store

logger = logging.getLogger(__name__)


class Runtime:
    def __init__(self, settings, *, provider=None, clock=time.time, connector_transport=None):
        self.settings = settings
        self.provider = provider
        self._owns_provider = provider is None
        self.clock = clock
        self.store = None
        self.connectors: dict[str, Connector] = {}
        self.platforms = Platforms(self, connector_transport)
        self.control_gate = asyncio.Lock()
        self.wake = asyncio.Event()
        self.scheduler = Scheduler(self)
        self._worker_enabled = False
        self._generations: dict[str, asyncio.Task] = {}
        self.ingestion = IngestionService(self)
        self.dispatch = DispatchService(self)
        self.memory = MemoryService(self)
        self.semantic = None

    @property
    def worker_enabled(self) -> bool:
        return self._worker_enabled

    def is_healthy(self) -> bool:
        return (
            self.store is not None
            and not self.store.db.closed
            and (not self._worker_enabled or self.scheduler.worker_alive)
        )

    async def start(self, *, worker=True):
        if self.store is not None:
            raise AppError("runtime_already_started")
        self.store = await Store.open(self.settings)
        try:
            self.platforms.configure()
            await self.store.load_style_history()
            mode = self.settings.semantic_retrieval
            encoder = await asyncio.to_thread(load_encoder, self.settings.semantic_model_dir, mode)
            self.semantic = (
                SemanticSearch(encoder, required=mode == "required") if encoder else None
            )
            await self.platforms.bind()
            await self.store.recover(self.clock())
            if self.provider is None:
                if self.settings.provider == "fake":
                    self.provider = FakeProvider()
                else:
                    from bae_pilot.models.anthropic import AnthropicProvider

                    self.provider = AnthropicProvider(self.settings)
            self.graph = ConversationGraph(self.provider, self.settings)
            self.connectors["mock"] = MockConnector(self.store, self.clock)
            self._worker_enabled = worker
            if worker:
                self.platforms.start()
                self.scheduler.start()
        except BaseException:
            self._worker_enabled = False
            await self.platforms.close()
            if self.semantic is not None:
                await self.semantic.close()
                self.semantic = None
            if self._owns_provider and self.provider is not None:
                await self.provider.close()
                self.provider = None
            await self.store.close()
            self.store = None
            raise

    async def close(self):
        self._worker_enabled = False
        await self.platforms.stop()
        await self.scheduler.close()
        await self.platforms.close()
        if self.semantic:
            await self.semantic.close()
            self.semantic = None
        if self.provider is not None:
            await self.provider.close()
            if self._owns_provider:
                self.provider = None
        if self.store:
            await self.store.close()
            self.store = None

    def connector_for(self, key):
        if key.channel == "mock":
            return self.connectors.get("mock")
        return self.platforms.accounts.get((key.channel, key.account_id))

    async def ingest(self, event, *, bound_channel=None, reply_context=None):
        accepted = await self.ingestion.accept(event, bound_channel, reply_context)
        if not accepted.duplicate and accepted.status != "echo":
            self._cancel_generation(event.key.scope)
        return accepted

    async def change_mode(self, key, mode, expected_revision):
        if mode == "auto" and self.settings.rule_for(key) is None:
            raise AppError("conversation_not_authorized", 403)
        async with self.control_gate:
            result = await self.store.change_mode(key, mode, expected_revision, self.clock())
            self._cancel_generation(key.scope)
        self.wake.set()
        return result

    async def change_global(self, mode, expected_revision, *, channel=None, account_id=None):
        key = None
        if channel is not None or account_id is not None:
            if not channel or not account_id:
                raise AppError("account_identity_required", 422)
            key = ConversationKey(channel=channel, account_id=account_id, conversation_id="control")
            if self.settings.account_for(key) is None:
                raise AppError("account_not_authorized", 403)
        async with self.control_gate:
            result = await self.store.change_control(mode, expected_revision, self.clock(), key)
            for scope in list(self._generations):
                active = ConversationKey.from_scope(scope)
                if key is None or (active.channel, active.account_id) == (channel, account_id):
                    self._cancel_generation(scope)
        self.wake.set()
        return result

    async def reconcile(self, send_id, confirmed_status=None):
        return await self.dispatch.reconcile(send_id, confirmed_status)

    def _cancel_generation(self, scope):
        # The revision change has committed. Never cancel the job that owns
        # the database transaction or a possibly in-flight channel send.
        task = self._generations.pop(scope, None)
        if task is not None:
            task.cancel()

    async def recall(self, key, query):
        scores = None
        if self.semantic and not asks_for_recap(query):
            scores = await self.semantic.scores(self.store, key, query)
        return await self.store.recall(key, query, scores=scores)

    async def writing_style(self, key):
        if self.settings.rule_for(key) is None:
            raise AppError("conversation_not_authorized", 403)
        return await self.store.writing_style(key)

    async def sync_memory(self, key):
        if self.settings.rule_for(key) is None:
            raise AppError("conversation_not_authorized", 403)
        result = await self.store.schedule_memory_sync(
            key, self.clock(), self.settings.max_pending_jobs
        )
        if result["scheduled"]:
            self.wake.set()
        return result

    async def _context_inputs(self, key, query):
        # Parallel readers have individual MVCC snapshots. A correction or
        # background commit during retrieval invalidates the combined view.
        for _ in range(3):
            generation = self.store.relationship_generation(key.scope)
            try:
                async with asyncio.TaskGroup() as group:
                    recent = group.create_task(self.store.recent_memory(key))
                    recall = group.create_task(self.recall(key, query))
                    profile = group.create_task(self.store.relationship_profile(key))
                    style = group.create_task(self.store.writing_style(key))
            except ExceptionGroup as errors:
                # Keep the underlying AppError for retry and budget handling.
                raise errors.exceptions[0] from None
            if generation == self.store.relationship_generation(key.scope):
                return profile.result(), style.result(), recent.result(), recall.result()
        raise AppError("context_changed", 503)

    async def _run_turn(self, key, context):
        context["channel"] = key.channel
        if not context.get("context_overflow"):
            queued = set(context["queued_event_ids"])
            messages = [m["text"] for m in context["messages"] if m["record_id"] in queued]
            profile, learned, recent, memories = await self._context_inputs(
                key, "\n".join(reversed(messages))
            )
            context.update(recent)
            context["writing_style"] = writing_style.for_reply(
                learned, messages, profile, context["style"]
            )
            context["relationship_profile"], context["relationship_memories"] = for_turn(
                profile, messages, memories
            )
            context["reply_pattern"] = response_patterns.for_reply(
                learned, messages, context["relationship_profile"], context["style"]
            )
        return await self.graph.run(context)

    async def _generate(self, key, context):
        scope = key.scope
        task = asyncio.create_task(self._run_turn(key, context))
        self._generations[scope] = task
        try:
            return (await task).model_dump()
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                # Shutdown leaves running work for durable recovery.
                raise
            # Only the Store can confirm this run really was superseded.
            return None
        finally:
            self._generations.pop(scope, None)

    async def _run_job(self, job):
        key = ConversationKey.from_scope(job["scope"])
        snapshot = None
        try:
            rule = self.settings.rule_for(key)
            if rule is None:
                # A durable job can outlive its conversation rule.
                return await self.store.finish_job(job["job_id"])
            if job["kind"] == "memory":
                await self.memory.update(key, job["payload"]["source_version"])
            else:
                snapshot = await self.store.snapshot(
                    key,
                    self.clock(),
                    self.settings.context_message_limit,
                    self.settings.max_context_chars,
                    defer_memories=True,
                )
                if snapshot:
                    result = await self._generate(key, {**snapshot, "style": rule.style})
                    await self.store.finish_run(
                        key,
                        snapshot,
                        result,
                        self.clock(),
                        self.settings.reply_ttl_s,
                        self.settings.min_send_interval_s,
                        self.settings.max_pending_jobs,
                    )
            await self.store.finish_job(job["job_id"])
        except Exception as exc:
            code = exc.code if isinstance(exc, AppError) else type(exc).__name__
            if snapshot:
                await self.store.fail_run(snapshot["run_id"], code)
            attempts = job["attempts"]
            budget_exhausted = isinstance(exc, AppError) and exc.code in {
                "context_too_large",
                "model_budget_exhausted",
            }
            retry = (
                self.clock() + 2**attempts
                if not budget_exhausted and attempts < self.settings.max_job_attempts
                else None
            )
            await self.store.finish_job(job["job_id"], error=code, retry_at=retry)
            if retry is None and snapshot:
                async with self.control_gate:
                    current = await self.store.conversation(key)
                    if current["revision"] == snapshot["revision"] and current["mode"] == "auto":
                        await self.store.change_mode(
                            key, "handoff", current["revision"], self.clock()
                        )
            logger.warning("job_failed", extra={"job_id": job["job_id"], "error_code": code})

    async def tick(self):
        return await self.scheduler.tick()

    async def drain(self, max_rounds=10000):
        return await self.scheduler.drain(max_rounds)
