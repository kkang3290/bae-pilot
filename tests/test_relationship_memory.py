"""Long-lived memory uses real PostgreSQL, real graph runs and only synthetic dialog."""

from importlib.resources import files

import psycopg
import pytest
from psycopg import sql

from bae_pilot.config import Settings
from bae_pilot.domain import AppError
from bae_pilot.storage.repositories import Store
from tests.helpers import RecordingProvider, message, running


async def test_upgrade_v1_is_explicit_atomic_and_preserves_snapshot(db_config):
    from bae_pilot.cli import database_command

    settings = Settings(**db_config)
    with psycopg.connect(db_config["database_url"]) as db:
        db.execute(
            sql.SQL("SET search_path TO {}").format(sql.Identifier(settings.database_schema))
        )
        db.execute(files("bae_pilot.storage").joinpath("schema.sql").read_text())
        db.execute(
            "INSERT INTO conversations(scope,channel,account_id,conversation_id,mode,memory_version)"
            " VALUES (%s,'mock','demo-account','demo-chat','auto',1)",
            (message().key.scope,),
        )
        for name in ("one", "two"):
            event = message("我喜欢喝热茶", event_id=name)
            db.execute(
                "INSERT INTO events(scope,event_id,payload_hash,payload,direction,text,status,received_at)"
                " VALUES (%s,%s,%s,%s,'inbound',%s,'handled',now())",
                (event.key.scope, name, event.payload_hash, event.model_dump_json(), event.text),
            )
        db.execute(
            "INSERT INTO memories(scope,kind,content,source_event_ids,source_version,created_at)"
            " VALUES (%s,'summary','旧快照','{1}',1,now())",
            (message().key.scope,),
        )
    with pytest.raises(AppError, match="database_upgrade_required"):
        await database_command(settings, "status")
    await database_command(settings, "init-db")
    await database_command(settings, "init-db")
    store = await Store.open(settings)
    try:
        assert await store._one("SELECT version FROM schema_version") == {"version": 3}
        assert (await store.memories(message().key))[0]["content"] == "旧快照"
        assert await store.relationship_memories(message().key) == []
        assert (await store.memory_batch(message().key, 2, 40))[2] == []
        from bae_pilot.agents.schemas import RelationshipChange

        item = RelationshipChange(**change(1, "我喜欢喝热茶"))
        await store.edit_relationship_memory(message().key, item, None, 1000)
        assert (await store.relationship_memories(message().key))[0]["recorded_by"] == "operator"
    finally:
        await store.close()


def change(
    source,
    quote,
    *,
    topic="饮品",
    category="preference",
    subject="peer",
    action="remember",
    content=None,
):
    return {
        "category": category,
        "subject": subject,
        "topic": topic,
        "action": action,
        "content": content or quote,
        "source_event_id": source,
        "quote": quote,
    }


async def test_relationship_changes_are_versioned_and_isolated(runtime):
    from bae_pilot.agents.schemas import RelationshipChange

    key = message().key
    first = await runtime.ingest(message("我爱喝热茶"))
    second = await runtime.ingest(message("现在只喝白水", event_id="second"))
    old = RelationshipChange(**change(first.record_id, "我爱喝热茶"))
    new = RelationshipChange(**change(second.record_id, "现在只喝白水", topic=" 饮品 "))
    await runtime.store.save_memories(key, first.record_id, [], 1000, changes=[old])
    await runtime.store.save_memories(key, second.record_id, [], 1001, changes=[new])
    await runtime.store.save_memories(key, first.record_id, [], 1002, changes=[old])
    current = await runtime.store.relationship_memories(key)
    assert [row["content"] for row in current] == ["现在只喝白水"]
    assert current[0]["reported_by"] == "peer"
    assert current[0]["source_event_id"] == second.record_id
    history = await runtime.store.relationship_memories(key, history=True)
    assert [row["is_current"] for row in history] == [False, True]
    assert history[1]["previous_id"] == history[0]["memory_id"]
    assert await runtime.store.relationship_memories(message(account_id="other").key) == []


@pytest.mark.parametrize(
    "damage", ["foreign", "unquoted", "bot", "old", "wrong_subject", "duplicate"]
)
async def test_invalid_evidence_rolls_back_both_memories(runtime, damage):
    from bae_pilot.agents.schemas import MemoryItem, RelationshipChange

    key = message().key
    foreign = await runtime.ingest(message("我爱喝茶", conversation_id="other"))
    old = await runtime.ingest(message("我爱喝茶"))
    await runtime.drain()
    previous = await runtime.store.memories(key)
    outgoing = (await runtime.store.messages(key))[-1]
    fresh = await runtime.ingest(message("我爱喝茶", event_id="fresh"))
    item = change(fresh.record_id, "我爱喝茶")
    if damage == "foreign":
        item["source_event_id"] = foreign.record_id
    elif damage == "unquoted":
        item["quote"] = "我爱咖啡"
    elif damage == "bot":
        item.update(source_event_id=outgoing["record_id"], quote=outgoing["text"])
    elif damage == "old":
        item["source_event_id"] = old.record_id
    elif damage == "wrong_subject":
        item["subject"] = "self"
    changes = [RelationshipChange(**item)] * (2 if damage == "duplicate" else 1)
    with pytest.raises(AppError, match="invalid_relationship"):
        await runtime.store.save_memories(
            key,
            fresh.record_id,
            [MemoryItem(kind="summary", content="不能写入", source_event_ids=[fresh.record_id])],
            1002,
            changes=changes,
        )
    assert await runtime.store.memories(key) == previous
    assert await runtime.store.relationship_memories(key) == []
    assert (await runtime.store.conversation(key))["memory_version"] == outgoing["record_id"]


async def test_agreement_status_and_old_relevant_experience_survive_newer_noise(runtime):
    from bae_pilot.agents.schemas import RelationshipChange

    key = message().key

    async def write(n, text, topic, category, action="remember"):
        accepted = await runtime.ingest(message(text, event_id=str(n)))
        delta = change(
            accepted.record_id,
            text,
            topic=topic,
            category=category,
            subject="shared",
            action=action,
        )
        await runtime.store.save_memories(
            key, accepted.record_id, [], 1000 + n, changes=[RelationshipChange(**delta)]
        )

    await write(0, "第一次旅行一起去了西湖", "第一次旅行", "experience")
    await write(1, "说好周六去爬山", "周六爬山", "agreement")
    await write(2, "周六爬山取消了", "周六爬山", "agreement", "cancel")
    for i in range(3, 18):
        await write(i, f"共读第{i}本书", f"读书{i}", "experience")
    selected = await runtime.store.recall(key, "你还记得西湖吗")
    assert selected[0]["content"] == "第一次旅行一起去了西湖"
    assert len(selected) <= 8
    assert not any(m["topic"] == "周六爬山" for m in selected)
    trip = await runtime.store.recall(key, "周六爬山")
    assert [(m["status"], m["quote"]) for m in trip if m["category"] == "agreement"] == [
        ("cancelled", "周六爬山取消了")
    ]
    assert await runtime.store.recall(message(account_id="other").key, "西湖") == []


async def test_incremental_extraction_and_recall_across_restart(db_config):
    provider = RecordingProvider()
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        first = await r.ingest(message("我喜欢喝桂花乌龙", occurred_at="2026-04-01T12:00:00+08:00"))
        second = await r.ingest(message("在吗", event_id="later"))
        provider.responses["memory"] = [{"changes": [change(first.record_id, "喜欢喝桂花乌龙")]}]
        await r.drain()
        memory = [req for role, req in provider.calls if role == "memory"]
        assert len(memory) == 1
        assert memory[0]["new_message_ids"] == [first.record_id, second.record_id]
        assert first.record_id in [row["record_id"] for row in memory[0]["messages"]]
        await r.ingest(message("晚安", event_id="late"))
        await r.drain()
        assert (await r.store.relationship_memories(message().key))[0][
            "content"
        ] == "喜欢喝桂花乌龙"

    after = RecordingProvider()
    async with running(db_config, provider=after, context_message_limit=1) as r:
        await r.ingest(message("我喜欢喝什么茶？", event_id="ask"))
        await r.drain()
        assert [role for role, _ in after.calls] == [
            "understanding",
            "strategy",
            "talk",
            "review",
            "memory",
        ]
        for _, req in after.calls:
            assert first.record_id not in [row["record_id"] for row in req["messages"]]
            (fact,) = req["relationship_memories"]
            assert fact["source_event_id"] == first.record_id
            assert fact["source_time"] == "2026-04-01T04:00:00+00:00"
            assert fact["quote"] == "喜欢喝桂花乌龙" and fact["reported_by"] == "peer"
            assert not set(fact) & {"scope", "memory_id", "terms", "previous_id", "created_at"}
        assert len(await r.store.outbox(message().key)) == 3


async def test_coalesced_jobs_extract_each_new_source_once_and_do_not_skip_early_turns(db_config):
    provider = RecordingProvider()
    async with running(db_config, provider=provider, context_message_limit=2) as r:
        accepted = [await r.ingest(message("你好", event_id=f"burst-{i}")) for i in range(45)]
        await r.drain()
        batches = [req["new_message_ids"] for role, req in provider.calls if role == "memory"]
        assert len(batches) == 2
        assert [source for batch in batches for source in batch] == [a.record_id for a in accepted]
        assert (await r.store.conversation(message().key))["memory_version"] == (
            await r.store.messages(message().key)
        )[-1]["record_id"]


async def test_no_reply_can_record_a_preference_without_creating_a_send(db_config):
    provider = RecordingProvider(talk=[{"action": "no_reply"}])
    async with running(db_config, provider=provider) as r:
        received = await r.ingest(message("别叫我小名，这条不用回"))
        provider.responses["memory"] = [
            {"changes": [change(received.record_id, "别叫我小名", topic="称呼")]}
        ]
        await r.drain()
        assert await r.store.outbox(message().key) == []
        assert [m["topic"] for m in await r.store.relationship_memories(message().key)] == ["称呼"]


async def test_recall_never_crowds_out_required_context_or_proves_a_new_fact():
    from bae_pilot.agents.graph import ConversationGraph
    from tests.test_context import inputs, raw

    recalled = dict(change(1, "喝茶"), status="active", reported_by="peer", source_time=1000)
    context = inputs([raw(2, "当前" * 260)], relationship_memories=[recalled], queued_event_ids=[2])
    provider = RecordingProvider(understanding=[{"needs_handoff": True}])
    await ConversationGraph(provider, Settings(max_context_chars=1000)).run(context)
    assert not provider.calls[0][1].get("relationship_memories")
    assert provider.calls[0][1]["messages"] == [raw(2, "当前" * 260)]
    provider = RecordingProvider(
        understanding=[{"facts": [{"statement": "没有原文", "source_event_ids": [1]}]}]
    )
    with pytest.raises(AppError, match="invalid_fact_evidence"):
        await ConversationGraph(provider, Settings()).run(context)
    assert provider.calls[0][1]["relationship_memories"][0]["quote"] == "喝茶"


async def test_offline_agent_remembers_both_speakers_and_completed_agreement(db_config):
    async with running(db_config, context_message_limit=2) as r:
        key = message().key
        await r.ingest(
            message("我喜欢喝美式", direction="outbound", origin="human", sender_id="self")
        )
        state = await r.store.conversation(key)
        await r.change_mode(key, "auto", state["revision"])
        await r.ingest(message("我喜欢喝拿铁", event_id="p1"))
        await r.ingest(message("我们第一次旅行去了杭州", event_id="e1"))
        await r.ingest(message("我们约好周六去爬山", event_id="a1"))
        await r.drain()
        await r.ingest(message("我现在喜欢喝红茶", event_id="p2"))
        await r.ingest(message("周六去爬山的约定完成了", event_id="a2"))
        await r.drain()
        rows = await r.store.relationship_memories(key)
        assert {(row["category"], row["subject"], row["quote"], row["status"]) for row in rows} == {
            ("preference", "peer", "我现在喜欢喝红茶", "active"),
            ("preference", "self", "我喜欢喝美式", "active"),
            ("experience", "shared", "我们第一次旅行去了杭州", "active"),
            ("agreement", "shared", "周六去爬山的约定完成了", "completed"),
        }
        for n, text, want in [
            (1, "还记得我们第一次旅行去了哪里吗？", "杭州"),
            (2, "还记得我喜欢喝什么吗？", "红茶"),
            (3, "还记得周六去爬山的约定吗？", "完成了"),
        ]:
            await r.ingest(message(text, event_id=f"query-{n}"))
            await r.drain()
            assert want in (await r.store.outbox(key))[-1]["text"]
        assert len(await r.store.relationship_memories(key, history=True)) == 6


async def test_offline_recall_uses_whole_turn_when_a_greeting_follows_the_question(runtime):
    await runtime.ingest(message("我喜欢喝拿铁"))
    await runtime.drain()
    await runtime.ingest(message("还记得我喜欢喝什么吗？", event_id="question"))
    await runtime.ingest(message("在吗", event_id="ping"))
    await runtime.drain()
    assert "拿铁" in (await runtime.store.outbox(message().key))[-1]["text"]


async def test_retracted_preference_does_not_return_as_active_background(db_config):
    provider = RecordingProvider()
    async with running(db_config, provider=provider) as r:
        for n, (text, action) in enumerate(
            [("我喜欢抹茶", "remember"), ("刚才的饮品偏好说错了", "retract")]
        ):
            source = await r.ingest(message(text, event_id=f"event-{n}"))
            provider.responses["memory"] = [
                {"changes": [change(source.record_id, text, action=action)]}
            ]
            await r.drain()
        assert await r.store.recall(message().key, "饮品 抹茶") == []
        assert (await r.store.relationship_memories(message().key))[0]["status"] == "retracted"


async def test_same_batch_cancellation_is_not_treated_as_pending(runtime):
    await runtime.ingest(message("我们约好周六去爬山"))
    cancel = await runtime.ingest(message("周六去爬山的约定取消了", event_id="cancel"))
    await runtime.drain()
    (row,) = await runtime.store.relationship_memories(message().key)
    assert row["source_event_id"] == cancel.record_id
    assert row["status"] == "cancelled"


async def test_oversized_backlog_splits_whole_messages_and_checkpoints_each_batch(db_config):
    import json

    provider = RecordingProvider()
    async with running(
        db_config, provider=provider, context_message_limit=1, max_context_chars=1400
    ) as r:
        ids = []
        for i in range(7):
            accepted = await r.ingest(message("字" * 550, event_id=f"e{i}"))
            ids.append(accepted.record_id)
        await r.memory.update(message().key, ids[-1])
        batches = [req for role, req in provider.calls if role == "memory"]
        assert [i for req in batches for i in req["new_message_ids"]] == ids
        for req in batches:
            assert len(json.dumps(req, ensure_ascii=False)) <= 1400
            assert all(len(m["text"]) == 550 for m in req["messages"])
        assert (await r.store.conversation(message().key))["memory_version"] == ids[-1]
        await r.memory.update(message().key, ids[-1])
        assert len(provider.calls) == len(batches)


async def test_quote_correction_with_unchanged_summary_is_persisted(runtime):
    from bae_pilot.agents.schemas import RelationshipChange

    key = message().key
    first = await runtime.ingest(message("我喜欢喝拿铁，不加糖"))
    initial = RelationshipChange(
        **change(first.record_id, "我喜欢喝拿铁", content="饮品偏好是拿铁")
    )
    original_id = await runtime.store.edit_relationship_memory(key, initial, None, 1000)
    corrected = initial.model_copy(update={"quote": "我喜欢喝拿铁，不加糖"})
    new_id = await runtime.store.edit_relationship_memory(key, corrected, original_id, 1001)
    assert new_id != original_id
    assert (await runtime.store.relationship_memories(key))[0]["quote"] == "我喜欢喝拿铁，不加糖"


async def test_failed_migration_rolls_back_even_the_first_ddl(db_config):
    settings = Settings(**db_config)
    schema = sql.Identifier(settings.database_schema)
    with psycopg.connect(db_config["database_url"]) as db:
        db.execute(sql.SQL("SET search_path TO {}").format(schema))
        db.execute(files("bae_pilot.storage").joinpath("schema.sql").read_text())
        db.execute("CREATE TABLE relationship_memories (unrelated text)")
    with pytest.raises(AppError, match="database_error"):
        await Store.open(settings, migrate=True)
    with psycopg.connect(db_config["database_url"]) as db:
        db.execute(sql.SQL("SET search_path TO {}").format(schema))
        assert db.execute("SELECT version FROM schema_version").fetchone() == (1,)
        assert (
            db.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name='conversations' AND column_name='relationship_start'",
                (settings.database_schema,),
            ).fetchall()
            == []
        )
