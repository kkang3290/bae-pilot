"""Concurrency checks use barriers, a real Postgres schema and controlled network boundaries."""

import asyncio
from collections import Counter

import pytest

from bae_pilot.agents.schemas import RelationshipChange
from bae_pilot.config import ConversationRule
from bae_pilot.connectors.mock import MockConnector
from bae_pilot.domain import AppError
from bae_pilot.models.fake import FakeProvider
from tests.helpers import Clock, message, running, start_sends


def rules(names):
    return [ConversationRule(conversation_id=name) for name in names]


async def test_blocked_sends_free_generation_slots_and_keep_same_scope_order(db_config):
    entered, release = asyncio.Event(), asyncio.Event()
    outbound = set()

    class Waiting(MockConnector):
        async def send(self, intent):
            outbound.add(intent.key.conversation_id)
            if len(outbound) == 4:
                entered.set()
            await release.wait()
            return await super().send(intent)

    async with running(db_config, conversations=rules("ABCDE"), semantic_retrieval="off") as r:
        r.connectors["mock"] = Waiting(r.store)
        for name in "ABCD":
            await r.ingest(message(conversation_id=name))
        await start_sends(r)
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await r.ingest(message(conversation_id="A", event_id="while-sending"))
            await r.ingest(message(conversation_id="E"))
            assert await r.tick() == 1
            await asyncio.gather(
                *(t for t in r.scheduler.tasks if t.get_name() == "baepilot-process")
            )
            assert {
                row["scope"]
                for row in await r.store._all(
                    "SELECT scope FROM jobs WHERE kind='process' AND status='pending'"
                )
            } == {message(conversation_id="A").key.scope}
            assert (await r.store.outbox(message(conversation_id="E").key))[0][
                "status"
            ] == "pending"
        finally:
            release.set()
            await r.drain()
        assert outbound == set("ABCDE")
        assert [
            row["status"] for row in await r.store.outbox(message(conversation_id="A").key)
        ] == ["sent", "sent"]


async def test_dispatch_saturation_keeps_outbox_pending_and_cancellable(db_config):
    first, release = asyncio.Event(), asyncio.Event()

    class Slow(MockConnector):
        async def send(self, intent):
            first.set()
            await release.wait()
            return await super().send(intent)

    async with running(db_config, conversations=rules("AB"), max_parallel_sends=1) as r:
        r.connectors["mock"] = Slow(r.store)
        for k in "AB":
            await r.ingest(message(conversation_id=k))
        await r.tick()
        await asyncio.gather(*r.scheduler.tasks)
        assert await r.tick() == 1
        try:
            await asyncio.wait_for(first.wait(), 2)
            (pending,) = await r.store._all("SELECT scope FROM outbox WHERE status='pending'")
            key = next(x for x in r.settings.conversations if x.scope == pending["scope"])
            state = await r.store.conversation(key)
            await r.change_mode(key, "paused", state["revision"])
        finally:
            release.set()
        await r.drain()
        assert (await r.store.outbox(key))[0]["status"] == "cancelled"


async def test_platform_spacing_is_durable_and_does_not_consume_attempts(db_config):
    clock = Clock()
    opts = dict(
        conversations=rules("ABC"), clock=clock, channel_limits={"mock": {"min_interval_s": 3}}
    )
    async with running(db_config, **opts) as r:
        for k in "ABC":
            await r.ingest(message(conversation_id=k))
        await r.drain()
        assert Counter(
            row["status"] for row in await r.store._all("SELECT status FROM outbox")
        ) == {"sent": 1, "pending": 2}
    async with running(db_config, **opts) as r:
        assert await r.tick() == 0
        for i in (2, 3):
            clock.advance(3)
            await r.drain()
            assert (await r.store._one("SELECT count(*) AS n FROM outbox WHERE status='sent'"))[
                "n"
            ] == i
        assert all(x["attempts"] == 1 for x in await r.store._all("SELECT attempts FROM jobs"))


async def test_two_memory_jobs_overlap_but_never_for_the_same_conversation(db_config):
    both, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Block(FakeProvider):
        async def complete(self, role, context, schema):
            if role == "memory":
                calls.append(tuple(context["new_message_ids"]))
                if len(calls) == 2:
                    both.set()
                await release.wait()
            return await super().complete(role, context, schema)

    async with running(
        db_config, conversations=rules("AB"), max_parallel_memory=3, provider=Block()
    ) as r:
        for k in "AB":
            await r.ingest(message(conversation_id=k))
        await start_sends(r)
        await asyncio.gather(*r.scheduler.tasks)
        assert await r.tick() == 2
        try:
            await asyncio.wait_for(both.wait(), 2)
            memory = set(r.scheduler.tasks)
            await r.ingest(message(conversation_id="A", event_id="new"))
            for _ in range(2):
                assert await r.tick() == 1
                await asyncio.gather(*(set(r.scheduler.tasks) - memory))
            assert await r.tick() == 0
            assert (
                await r.store._one(
                    "SELECT count(*) AS n FROM jobs WHERE kind='memory' AND status='pending'"
                )
            )["n"] == 1
            assert len(calls) == 2
        finally:
            release.set()
            await r.drain()
        assert len(calls) == 3 and len({i for batch in calls for i in batch}) == 3


async def test_readers_are_independent_read_only_and_writer_is_still_exclusive(db_config):
    async with running(db_config, db_read_pool_size=2) as r:
        async with asyncio.timeout(3):
            async with r.store.read() as a, r.store.read() as b:
                assert (
                    len({a.db.info.backend_pid, b.db.info.backend_pid, r.store.db.info.backend_pid})
                    == 3
                )
                assert (await a._one("SHOW transaction_read_only"))["transaction_read_only"] == "on"
                await r.ingest(message())
                assert (await b._one("SELECT count(*) AS n FROM events"))["n"] == 1
        await r.store.db.close()
        with pytest.raises(AppError, match="database_error"):
            await r.store.messages(message().key)
        with pytest.raises(AppError, match="database_error"):
            await r.tick()


async def test_context_reads_actually_overlap(runtime, monkeypatch):
    entered = set()
    ready = asyncio.Event()

    async def wait(name):
        entered.add(name)
        if len(entered) == 4:
            ready.set()
        await ready.wait()

    async def recent(*args):
        await wait("recent")
        return {"memory_version": 0, "memories": []}

    async def recall(*args):
        await wait("recall")
        return []

    async def profile(*args):
        await wait("profile")
        return {"preferences": [], "observations": []}

    async def style(*args):
        await wait("style")
        return {"state": "disabled"}

    monkeypatch.setattr(runtime.store, "recent_memory", recent)
    monkeypatch.setattr(runtime, "recall", recall)
    monkeypatch.setattr(runtime.store, "relationship_profile", profile)
    monkeypatch.setattr(runtime.store, "writing_style", style)
    await runtime.ingest(message())
    await asyncio.wait_for(runtime.drain(), 2)
    assert entered == {"recent", "recall", "profile", "style"}
    assert (await runtime.store.outbox(message().key))[0]["status"] == "sent"


async def test_failed_context_read_cancels_other_readers(runtime, monkeypatch):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def recall(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def profile(*args):
        await started.wait()
        raise AppError("database_error", 503)

    monkeypatch.setattr(runtime, "recall", recall)
    monkeypatch.setattr(runtime.store, "relationship_profile", profile)
    with pytest.raises(AppError, match="database_error"):
        await asyncio.wait_for(runtime._context_inputs(message().key, "query"), 2)
    assert stopped.is_set()


async def test_correction_during_parallel_reads_reloads_the_snapshot(runtime, monkeypatch):
    event = message("我喜欢喝茶")
    accepted = await runtime.ingest(event)
    change = RelationshipChange(
        category="preference",
        subject="peer",
        topic="饮品",
        content=event.text,
        quote=event.text,
        source_event_id=accepted.record_id,
        action="remember",
    )
    memory_id = await runtime.store.edit_relationship_memory(
        event.key, change, None, runtime.clock()
    )
    original = runtime.recall
    calls = []

    async def recall(*args):
        result = await original(*args)
        calls.append(result)
        if len(calls) == 1:
            await runtime.store.edit_relationship_memory(
                event.key,
                change.model_copy(update={"action": "retract"}),
                memory_id,
                runtime.clock(),
            )
        return result

    monkeypatch.setattr(runtime, "recall", recall)
    _, _, _, current = await runtime._context_inputs(event.key, "喝茶")
    assert calls[0][0]["memory_id"] == memory_id
    assert len(calls) == 2 and current == []


async def test_throttled_replies_expire_without_sending_or_waiting_for_next_slot(db_config):
    clock = Clock()
    async with running(
        db_config,
        clock=clock,
        conversations=rules("AB"),
        reply_ttl_s=2,
        channel_limits={"mock": {"min_interval_s": 600}},
    ) as r:
        for name in "AB":
            await r.ingest(message(conversation_id=name))
        await r.drain()
        clock.advance(2)
        await r.drain()
        assert await r.store._all("SELECT status,error FROM outbox ORDER BY cursor") == [
            {"status": "sent", "error": None},
            {"status": "cancelled", "error": "reply_expired"},
        ]


async def test_dispatch_runs_while_all_readers_are_busy(db_config):
    async with running(db_config, db_read_pool_size=1) as r:
        await r.ingest(message())
        await r.tick()
        await asyncio.gather(*r.scheduler.tasks)
        async with r.store.read():
            async with asyncio.timeout(1):
                assert await r.tick() == 1
                await asyncio.gather(*r.scheduler.tasks)
        assert (await r.store.outbox(message().key))[0]["status"] == "sent"


async def test_queued_during_send_waits_for_unknown_receipt_then_resumes(runtime):
    entered, release = asyncio.Event(), asyncio.Event()

    class DelayedReceipt(MockConnector):
        async def send(self, intent):
            await super().send(intent)
            entered.set()
            await release.wait()
            raise TimeoutError

    runtime.connectors["mock"] = DelayedReceipt(runtime.store)
    await runtime.ingest(message())
    await start_sends(runtime)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        queued = await runtime.ingest(message(event_id="while-sending"))
        assert queued.status == "queued"
    finally:
        release.set()
    await runtime.drain()
    (unknown,) = await runtime.store.outbox(message().key)
    assert unknown["status"] == "unknown"
    runtime.connectors["mock"] = MockConnector(runtime.store)
    await runtime.reconcile(unknown["send_id"])
    await runtime.drain()
    assert [row["status"] for row in await runtime.store.outbox(message().key)] == ["sent", "sent"]
    assert (await runtime.store.event(queued.record_id))["status"] == "handled"


async def test_live_worker_wakes_for_debounce_and_for_a_throttled_channel(db_config):
    sent = asyncio.Event()

    class Count(MockConnector):
        count = 0

        async def send(self, intent):
            result = await super().send(intent)
            self.count += 1
            if self.count == 2:
                sent.set()
            return result

    async with running(
        db_config,
        conversations=rules("AB"),
        debounce_s=0.05,
        channel_limits={"mock": {"min_interval_s": 0.1}},
    ) as r:
        r.connectors["mock"] = Count(r.store)
        r.scheduler.start()
        for name in "AB":
            await r.ingest(message(conversation_id=name))
        await asyncio.wait_for(sent.wait(), 3)
        await r.drain()
        assert r.connectors["mock"].count == 2


async def test_next_channel_slot_opens_before_slow_send_finishes(db_config):
    both, release = asyncio.Event(), asyncio.Event()

    class Slow(MockConnector):
        count = 0

        async def send(self, intent):
            self.count += 1
            if self.count == 2:
                both.set()
            await release.wait()
            return await super().send(intent)

    async with running(
        db_config,
        conversations=rules("AB"),
        channel_limits={"mock": {"max_parallel": 2, "min_interval_s": 0.1}},
    ) as r:
        r.connectors["mock"] = Slow(r.store)
        for name in "AB":
            await r.ingest(message(conversation_id=name))
        await r.tick()
        await asyncio.gather(*r.scheduler.tasks)
        r.scheduler.start()
        try:
            await asyncio.wait_for(both.wait(), 2)
        finally:
            release.set()
            await r.drain()


async def test_recent_snapshot_tracks_a_memory_commit_during_context_assembly(runtime, monkeypatch):
    from bae_pilot.agents.schemas import MemoryItem

    event = message()
    accepted = await runtime.ingest(event)
    old = await runtime.store.snapshot(event.key, runtime.clock(), 40, 32000)
    recall = runtime.recall
    updated = False

    async def commit(*args):
        nonlocal updated
        if not updated:
            updated = True
            item = MemoryItem(
                kind="statement", content="new snapshot", source_event_ids=[accepted.record_id]
            )
            await runtime.store.save_memories(
                event.key, accepted.record_id, [item], runtime.clock()
            )
        return await recall(*args)

    monkeypatch.setattr(runtime, "recall", commit)
    context = {**old, "style": "自然"}
    await runtime._run_turn(event.key, context)
    assert context["memory_version"] == accepted.record_id
    assert context["memories"][0]["content"] == "new snapshot"


async def test_dispatch_rejects_a_mismatched_conversation_before_claim(db_config):
    async with running(db_config, conversations=rules("AB")) as r:
        source, other = r.settings.conversations
        await r.ingest(message(conversation_id="A"))
        await r.tick()
        await asyncio.gather(*r.scheduler.tasks)
        (row,) = await r.store.outbox(source)
        await r.dispatch.send_pending(row["send_id"], other.scope)
        assert await r.store.mock_receipt(row["send_id"]) is None
        assert (await r.store.delivery(row["send_id"]))["status"] == "pending"
        await r.drain()
        assert (await r.store.mock_receipt(row["send_id"]))["scope"] == source.scope
