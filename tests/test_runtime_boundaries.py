import asyncio

import pytest

from bae_pilot.agents.schemas import MemoryItem, MemoryUpdate, UnderstandingResult
from bae_pilot.config import Account, ConversationRule, Settings
from bae_pilot.connectors.mock import MockConnector
from bae_pilot.models.fake import FakeProvider
from bae_pilot.services.runtime import Runtime
from tests.helpers import Clock, RecordingProvider, message, running, start_sends


async def test_memory_runs_even_when_a_full_page_of_foreground_jobs_is_due(db_config):
    rules = [ConversationRule(conversation_id=f"chat-{i}") for i in range(100)]
    async with running(db_config, conversations=[ConversationRule(), *rules], max_parallel=1) as r:
        source = await r.ingest(message("我喜欢喝茶"))
        await start_sends(r)
        await asyncio.gather(*r.scheduler.tasks)  # Delivery queued memory for the next tick.

        for rule in rules:
            await r.ingest(message(conversation_id=rule.conversation_id))
        started = await r.tick()
        await asyncio.gather(*r.scheduler.tasks)

        assert started == 2
        assert (await r.store.memories(message().key))[0]["source_event_ids"] == [source.record_id]
        assert len(await r.store.outbox(message(conversation_id="chat-0").key)) == 1


async def test_slow_background_memory_does_not_block_foreground_with_one_slot(db_config):
    entered, release, second_sent = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class SlowMemory(FakeProvider):
        async def complete(self, role, context, schema):
            if role == "memory" and not entered.is_set():
                entered.set()
                await release.wait()
            return await super().complete(role, context, schema)

    r = Runtime(
        Settings(**db_config, debounce_s=0, min_send_interval_s=0, max_parallel=1),
        provider=SlowMemory(),
    )
    await r.start(worker=False)

    class ObservedChannel(MockConnector):
        async def send(self, intent):
            outcome = await super().send(intent)
            if len(await self.store.outbox(intent.key)) == 2:
                second_sent.set()
            return outcome

    r.connectors["mock"] = ObservedChannel(r.store)
    drain = None
    try:
        await r.ingest(message())
        drain = asyncio.create_task(r.drain())
        await asyncio.wait_for(entered.wait(), 2)
        await r.ingest(message(event_id="two"))
        await r.tick()
        await asyncio.wait_for(second_sent.wait(), 1)
        release.set()
        await drain
        assert [x["status"] for x in await r.store.outbox(message().key)] == ["sent", "sent"]
    finally:
        release.set()
        if drain:
            await asyncio.gather(drain, return_exceptions=True)
        await r.close()


async def test_context_budget_includes_style_and_memory_not_only_message_text(db_config):
    settings = Settings(
        **db_config,
        debounce_s=0,
        max_context_chars=1000,
        max_job_attempts=1,
        conversations=[ConversationRule(style="很长的风格" * 250)],
    )
    r = Runtime(settings)
    await r.start(worker=False)
    try:
        await r.ingest(message())
        await r.drain()
        run = await r.store.latest_run(message().key)
        assert run["status"] == "failed" and run["error"] == "context_too_large"
        assert await r.store.outbox(message().key) == []
    finally:
        await r.close()


async def test_oversized_pending_input_fails_once_without_confirming_or_calling_model(db_config):
    provider = RecordingProvider()
    async with running(db_config, provider=provider, max_context_chars=1000) as r:
        accepted = await r.ingest(message("当前" * 1500))
        await r.drain()
        state = await r.store.conversation(message().key)
        assert state["mode"] == "handoff" and state["last_processed"] == 0
        assert (await r.store.event(accepted.record_id))["status"] == "ignored_control"
        run = await r.store.latest_run(message().key)
        assert run["status"] == "failed" and run["error"] == "context_too_large"
        jobs = await r.store._all("SELECT status,attempts,error FROM jobs WHERE kind='process'")
        assert jobs == [{"status": "failed", "attempts": 1, "error": "context_too_large"}]
        assert await r.store.outbox(message().key) == []
        assert provider.calls == []


async def test_oversized_role_output_does_not_restart_graph(db_config):
    provider = RecordingProvider(understanding=[UnderstandingResult(unknowns=["未知" * 1500])])
    async with running(db_config, provider=provider, max_context_chars=1200) as r:
        await r.ingest(message("需要谈谈"))
        await r.drain()
        assert (await r.store.conversation(message().key))["mode"] == "handoff"
        assert [role for role, _ in provider.calls] == ["understanding"]
        assert await r.store.outbox(message().key) == []
        assert (await r.store.latest_run(message().key))["error"] == "context_too_large"


async def test_memory_overflow_keeps_prior_snapshot_and_successful_delivery(db_config):
    async with running(db_config, max_context_chars=1000) as r:
        old = await r.ingest(message("历史" * 1500))
        await r.store.save_memories(
            message().key,
            old.record_id,
            [
                MemoryItem(
                    kind="summary", content="已保存的明确边界", source_event_ids=[old.record_id]
                )
            ],
            r.clock(),
        )
        prior = await r.store.memories(message().key)
        state = await r.store.conversation(message().key)
        paused = await r.change_mode(message().key, "paused", state["revision"])
        await r.change_mode(message().key, "auto", paused["revision"])
        await r.ingest(message(event_id="new"))
        await r.drain()
        assert (await r.store.conversation(message().key))["mode"] == "auto"
        assert (await r.store.conversation(message().key))["memory_version"] == old.record_id
        assert await r.store.memories(message().key) == prior
        assert [row["status"] for row in await r.store.outbox(message().key)] == ["sent"]
        jobs = await r.store._all("SELECT status,attempts,error FROM jobs WHERE kind='memory'")
        assert jobs == [{"status": "failed", "attempts": 1, "error": "context_too_large"}]


async def test_temporary_provider_failure_still_retries_with_backoff(db_config):
    class Flaky(FakeProvider):
        failed = False

        async def complete(self, role, context, schema):
            if role == "talk" and not self.failed:
                self.failed = True
                raise TimeoutError("synthetic transient failure")
            return await super().complete(role, context, schema)

    clock = Clock()
    async with running(db_config, provider=Flaky(), clock=clock) as r:
        await r.ingest(message())
        await r.drain()
        assert (await r.store.conversation(message().key))["mode"] == "auto"
        assert await r.store.outbox(message().key) == []
        assert await r.tick() == 0
        clock.advance(2)
        await r.drain()
        assert [row["status"] for row in await r.store.outbox(message().key)] == ["sent"]
        assert await r.store._all("SELECT status,attempts FROM jobs WHERE kind='process'") == [
            {"status": "done", "attempts": 2}
        ]


async def test_old_revision_overflow_cannot_handoff_newer_messages(db_config):
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowUnderstanding(FakeProvider):
        async def complete(self, role, context, schema):
            # The replacement turn includes the original request and needs understanding too.
            if role == "understanding" and not entered.is_set():
                entered.set()
                await release.wait()
                return UnderstandingResult(unknowns=["未知" * 1500])
            return await super().complete(role, context, schema)

    async with running(db_config, provider=SlowUnderstanding(), max_context_chars=1200) as r:
        try:
            await r.ingest(message("需要谈谈"))
            await r.tick()
            await asyncio.wait_for(entered.wait(), 5)
            # Model an invalidation that races past the in-process cancellation signal.
            await r.store.ingest(
                message(event_id="newer"),
                initial_mode="auto",
                authorized=True,
                now=r.clock(),
                debounce=0,
                max_wait=0,
                capacity=10,
            )
            release.set()
            await r.drain()
            assert (await r.store.conversation(message().key))["mode"] == "auto"
            assert [row["status"] for row in await r.store.outbox(message().key)] == ["sent"]
            latest = await r.store.latest_run(message().key)
            assert latest["status"] == "completed"
            assert latest["result"]["model_calls"] == 4
            assert await r.store._all("SELECT error FROM runs WHERE status='failed'") == [
                {"error": "context_too_large"}
            ]
        finally:
            release.set()


async def test_concurrent_duplicate_events_only_create_one_delivery(runtime):
    results = await asyncio.gather(*(runtime.ingest(message()) for _ in range(10)))
    assert sum(not item.duplicate for item in results) == 1
    await runtime.drain()
    assert len(await runtime.store.outbox(message().key)) == 1


@pytest.mark.parametrize("control", ["conversation", "human", "account", "global"])
async def test_control_interrupts_only_affected_generations(db_config, control):
    release = asyncio.Event()
    blocked = {name: asyncio.Event() for name in ("甲", "乙")}
    cancelled = {name: asyncio.Event() for name in blocked}

    class Waiting(FakeProvider):
        async def complete(self, role, context, schema):
            if role == "talk":
                name = context["messages"][0]["text"]
                blocked[name].set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled[name].set()
                    raise
            return await super().complete(role, context, schema)

    async with running(
        db_config,
        provider=Waiting(),
        accounts=[Account(), Account(account_id="other")],
        conversations=[ConversationRule(), ConversationRule(account_id="other")],
    ) as r:
        a, b = message("甲"), message("乙", account_id="other")
        await r.ingest(a)
        await r.ingest(b)
        await r.tick()
        for ready in blocked.values():
            await asyncio.wait_for(ready.wait(), 2)
        assert (await r.ingest(b)).duplicate
        if control == "human":
            await r.ingest(
                message(
                    "我来", event_id="human", direction="outbound", origin="human", sender_id="self"
                )
            )
        elif control == "conversation":
            state = await r.store.conversation(a.key)
            await r.change_mode(a.key, "paused", state["revision"])
        elif control == "account":
            await r.change_global("paused", 0, channel="mock", account_id="demo-account")
        else:
            await r.change_global("stopped", 0)
        await asyncio.wait_for(cancelled["甲"].wait(), 2)
        if control == "global":
            await asyncio.wait_for(cancelled["乙"].wait(), 2)
        release.set()
        await r.drain()
        assert (await r.store.latest_run(a.key))["status"] == "superseded"
        assert await r.store.outbox(a.key) == []
        assert [row["status"] for row in await r.store.outbox(b.key)] == (
            [] if control == "global" else ["sent"]
        )


async def test_unsupported_media_is_not_treated_as_understood_text(runtime):
    incoming = message(message_type="image", text="")
    await runtime.ingest(incoming)
    await runtime.drain()
    assert (await runtime.store.conversation(incoming.key))["mode"] == "handoff"
    assert await runtime.store.outbox(incoming.key) == []


async def test_failed_memory_extraction_cannot_reference_another_conversation(db_config):
    class WrongEvidence(FakeProvider):
        async def complete(self, role, context, schema):
            if role == "memory":
                return MemoryUpdate(
                    items=[
                        MemoryItem(kind="statement", content="越界内容", source_event_ids=[999999])
                    ]
                )
            return await super().complete(role, context, schema)

    async with running(db_config, provider=WrongEvidence(), max_job_attempts=1) as r:
        await r.ingest(message())
        await r.drain()
        assert await r.store.memories(message().key) == []
        assert (await r.store.outbox(message().key))[0]["status"] == "sent"


async def test_account_pause_reports_only_its_own_inflight_sends(db_config):
    entered, release = asyncio.Event(), asyncio.Event()
    r = Runtime(
        Settings(
            **db_config,
            debounce_s=0,
            min_send_interval_s=0,
            accounts=[Account(), Account(account_id="second-account")],
            conversations=[ConversationRule(), ConversationRule(account_id="second-account")],
        )
    )
    await r.start(worker=False)
    active_calls = 0

    class SlowChannel(MockConnector):
        async def send(self, intent):
            nonlocal active_calls
            active_calls += 1
            if active_calls == 2:
                entered.set()
            await release.wait()
            return await super().send(intent)

    r.connectors["mock"] = SlowChannel(r.store)
    try:
        await r.ingest(message())
        await r.ingest(message(account_id="second-account"))
        await start_sends(r)
        await asyncio.wait_for(entered.wait(), 2)
        paused = await r.change_global("paused", 0, channel="mock", account_id="demo-account")
        assert paused["in_flight"] == 1
        release.set()
        await r.drain()
        ignored = await r.ingest(message(event_id="two"))
        await r.ingest(message(account_id="second-account", event_id="two"))
        await r.drain()
        assert ignored.status == "ignored_mode"
        assert len(await r.store.outbox(message().key)) == 1
        assert len(await r.store.outbox(message(account_id="second-account").key)) == 2
    finally:
        release.set()
        await r.close()
