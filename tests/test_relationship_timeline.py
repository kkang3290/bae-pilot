"""Evidence, chronology and lifecycle of relationship milestones and feelings."""

from importlib.resources import files

import psycopg
import pytest
from psycopg import sql
from pydantic import ValidationError

from bae_pilot.agents.schemas import RelationshipChange
from bae_pilot.config import Settings
from bae_pilot.domain import AppError
from bae_pilot.storage.repositories import Store
from tests.helpers import RecordingProvider, message, running
from tests.test_relationship_memory import change


async def say(runtime, n, text, **kw):
    accepted = await runtime.ingest(message(text, event_id=f"timeline-{n}", **kw))
    await runtime.drain()
    return accepted.record_id


async def test_older_explicit_dates_survive_restart_and_unknown_dates_remain_unknown(db_config):
    async with running(db_config, context_message_limit=1) as r:
        await say(r, 1, "我们第一次旅行去了杭州", occurred_at="2026-01-02T00:15:00+08:00")
        await say(r, 2, "我们是2024年5月20日认识的", occurred_at="2026-04-01T08:00:00+08:00")
    provider = RecordingProvider()
    async with running(db_config, context_message_limit=1, provider=provider) as r:
        key = message().key
        entries = await r.store.relationship_timeline(key)
        assert [row["timeline_day"] for row in entries] == ["2024-05-20", "2026-01-02"]
        assert [row["happened_on"] for row in entries] == ["2024-05-20", None]
        await say(r, 3, "你还记得我们什么时候认识的吗？")
        assert "2024年5月20日" in (await r.store.outbox(key))[-1]["text"]
        for role, req in provider.calls:
            match = next(x for x in req["relationship_memories"] if x["topic"] == "认识")
            assert match["happened_on"] == "2024-05-20", role
            assert match["source_time"].startswith("2026-04-01")
            assert "timeline_day" not in match


async def test_history_uses_prior_preference_but_today_only_gets_current(db_config):
    provider = RecordingProvider()
    async with running(db_config, context_message_limit=1, provider=provider) as r:
        key = message().key
        await say(r, 1, "我喜欢喝拿铁")
        await say(r, 2, "我现在喜欢喝红茶")
        provider.calls.clear()
        await say(r, 3, "还记得我以前喜欢喝什么吗？")
        reply = (await r.store.outbox(key))[-1]["text"]
        assert "拿铁" in reply and "红茶" in reply
        for role, req in provider.calls:
            current = req["relationship_memories"][0]
            assert current["quote"] == "我现在喜欢喝红茶"
            assert [v["quote"] for v in current["earlier"]] == ["我喜欢喝拿铁"], role
            assert "memory_id" not in str(current["earlier"])
        provider.calls.clear()
        await say(r, 4, "还记得我现在喜欢喝什么吗？")
        assert "拿铁" not in (await r.store.outbox(key))[-1]["text"]
        for _, req in provider.calls:
            assert not any("earlier" in v for v in req.get("relationship_memories", []))


async def test_same_batch_conflict_and_repair_do_not_disappear_or_imply_current_mood(db_config):
    async with running(db_config, context_message_limit=1, semantic_retrieval="off") as r:
        key = message().key
        for i, text in enumerate(
            [
                "我们因为迟到吵架了",
                "因为迟到，我很难过",
                "迟到的事我们已经说开了",
                "关于迟到，我现在释怀了",
            ]
        ):
            await r.ingest(message(text, event_id=f"event-{i}"))
        await r.drain()
        timeline = await r.store.relationship_timeline(key, topic="迟到")
        assert [m["category"] for m in timeline] == [
            "experience",
            "feeling",
            "experience",
            "feeling",
        ]
        assert [m["is_current"] for m in timeline] == [False, False, True, True]
        await say(r, 5, "还记得我们因为迟到吵架后怎么样了吗？")
        reply = (await r.store.outbox(key))[-1]["text"]
        assert "吵架" in reply and "说开" in reply
        assert not any(m["category"] == "feeling" for m in await r.recall(key, "你好"))
        assert not any(m["category"] == "feeling" for m in await r.recall(key, "我现在很难过"))
        await say(r, 6, "还记得我当时对迟到的感受吗？")
        reply = (await r.store.outbox(key))[-1]["text"]
        assert "很难过" in reply and "释怀" in reply


@pytest.mark.parametrize("date", ["2026-02-29", "2026-03-01", "上个月", "2026-02-2"])
def test_dates_must_be_calendar_dates_literally_supported_by_quote(date):
    with pytest.raises(ValidationError):
        RelationshipChange(
            **change(1, "我们2026年2月2日认识", category="experience"), happened_on=date
        )


async def test_feelings_require_literal_evidence_and_cannot_be_assigned_to_other_person(runtime):
    key = message().key
    source = await runtime.ingest(message("关于迟到，我很难过"))
    base = change(source.record_id, "我很难过", category="feeling", topic="迟到")
    for invalid in ({"subject": "shared"}, {"content": "对方对这段关系彻底失望"}):
        with pytest.raises(ValidationError):
            RelationshipChange(**{**base, **invalid})
    other = RelationshipChange(**{**base, "subject": "self"})
    with pytest.raises(AppError, match="invalid_relationship_subject"):
        await runtime.store.save_memories(key, source.record_id, [], 1000, changes=[other])
    assert not await runtime.store.relationship_timeline(key)


async def test_correction_and_retraction_do_not_resurrect_wrong_history(runtime):
    key = message().key
    prior = None
    for i, (text, action) in enumerate(
        [
            ("我喝绿茶", "remember"),
            ("我改喝奶茶", "progress"),
            ("说错了，改喝豆浆", "remember"),
            ("别记这件事", "retract"),
            ("我喝橙汁", "remember"),
        ]
    ):
        src = await runtime.ingest(message(text, event_id=f"drink{i}"))
        correction = RelationshipChange(**change(src.record_id, text, action=action))
        prior = await runtime.store.edit_relationship_memory(key, correction, prior, 1000 + i)
        if i == 2:
            assert [m["quote"] for m in await runtime.store.relationship_timeline(key)] == [
                "我喝绿茶",
                text,
            ]
        if i == 3:
            assert not await runtime.store.relationship_timeline(key)
            assert not await runtime.recall(key, "以前喝绿茶吗？")
    assert [m["quote"] for m in await runtime.store.relationship_timeline(key)] == ["我喝橙汁"]
    assert len(await runtime.store.relationship_memories(key, history=True)) == 5
    assert all("earlier" not in row for row in await runtime.recall(key, "以前喝绿茶吗？"))


async def test_v2_upgrade_preserves_current_without_reclassifying_edits_as_life_events(db_config):
    settings = Settings(**db_config)
    key = message().key
    with psycopg.connect(db_config["database_url"]) as db:
        db.execute(
            sql.SQL("SET search_path TO {}").format(sql.Identifier(settings.database_schema))
        )
        for name in ("schema.sql", "002_relationship_memory.sql"):
            db.execute(files("bae_pilot.storage").joinpath(name).read_text())
        db.execute(
            "INSERT INTO conversations(scope,channel,account_id,conversation_id,mode) VALUES (%s,'mock','demo-account','demo-chat','auto')",
            (key.scope,),
        )
        for i, text in enumerate(["误记", "更正", "撤回"], 1):
            db.execute(
                "INSERT INTO events(scope,event_id,payload_hash,payload,direction,text,status,received_at) VALUES (%s,%s,'hash','{}','inbound',%s,'handled',now())",
                (key.scope, str(i), text),
            )
            db.execute(
                """INSERT INTO relationship_memories(scope,category,subject,topic,content,status,reported_by,recorded_by,source_event_id,quote,source_version,is_current,terms,created_at)
                          VALUES(%s,'preference','peer',%s,%s,%s,'peer','operator',%s,%s,%s,%s,'{}',now())""",
                (
                    key.scope,
                    "称呼" if i == 3 else "饮品",
                    text,
                    "retracted" if i == 3 else "active",
                    i,
                    text,
                    i,
                    i != 1,
                ),
            )
    with pytest.raises(AppError, match="database_upgrade_required"):
        await Store.open(settings)
    for _ in range(2):
        store = await Store.open(settings, migrate=True)
        try:
            assert len(await store.relationship_memories(key, history=True)) == 3
            assert [row["quote"] for row in await store.relationship_timeline(key)] == ["更正"]
        finally:
            await store.close()


async def test_shared_recap_keeps_the_beginning_and_recent_events_in_order(db_config):
    provider = RecordingProvider()
    async with running(
        db_config, context_message_limit=1, provider=provider, semantic_retrieval="off"
    ) as r:
        await say(r, 0, "我们是2020年2月29日认识的")
        for i, activity in enumerate(
            ["旅行", "合照", "唱歌", "跳舞", "滑雪", "潜水", "散步", "下棋", "看电影"], 1
        ):
            await say(
                r, i, f"我们第一次{activity}在杭州", occurred_at=f"2021-07-{i:02d}T20:00:00+08:00"
            )
        await say(r, 10, "因为迟到，我很难过")
        provider.calls.clear()
        await say(r, 11, "还记得我们一路走来都经历了什么吗？")
        for role, req in provider.calls:
            records = req["relationship_memories"]
            assert [m["topic"] for m in records] == [
                "认识",
                "第一次旅行",
                "第一次跳舞",
                "第一次滑雪",
                "第一次潜水",
                "第一次散步",
                "第一次下棋",
                "第一次看电影",
            ], role
            assert all(m["subject"] == "shared" and m["category"] == "experience" for m in records)
            assert "很难过" not in str(records)
        reply = (await r.store.outbox(message().key))[-1]["text"]
        assert "2020年2月29日" in reply and "看电影" in reply


async def test_old_quote_can_select_its_new_topic_outside_recent_fallback(db_config):
    async with running(db_config, semantic_retrieval="off") as r:
        for i, (topic, text, action) in enumerate(
            [
                ("饮品", "燕麦拿铁", "remember"),
                ("饮品", "白开水", "progress"),
                ("运动", "徒步", "remember"),
                ("花", "月季", "remember"),
            ]
        ):
            msg = message(text, event_id=f"p{i}")
            source = (await r.ingest(msg)).record_id
            entry = RelationshipChange(**change(source, text, topic=topic, action=action))
            await r.store.save_memories(msg.key, source, [], 1000 + i, changes=[entry])
        assert "饮品" not in [m["topic"] for m in await r.recall(msg.key, "燕麦拿铁")]
        match = (await r.recall(msg.key, "以前的燕麦拿铁"))[0]
        assert match["quote"] == "白开水" and match["earlier"][0]["quote"] == "燕麦拿铁"


def test_history_budget_never_separates_old_quotes_from_their_latest_statement():
    from bae_pilot.models.context import add_relationship_memories, context_chars

    step = {
        "status": "active",
        "reported_by": "peer",
        "source_event_id": 4,
        "quote": "旧",
        "source_time": 900,
    }
    item = {
        **step,
        "category": "preference",
        "topic": "饮品",
        "subject": "peer",
        "content": "最新",
        "quote": "最新",
        "earlier": [step] * 3,
    }
    for available in (0, 250, 500, 1100, 4096):
        payload = {"other": 123}
        before = context_chars(payload)
        added = add_relationship_memories(payload, [item] * 8, available=available, max_chars=32000)
        assert context_chars(payload) - before == added <= available
        rows = payload.get("relationship_memories", [])
        assert sum(1 + len(m.get("earlier", [])) for m in rows) <= 8
        assert all(m["quote"] == "最新" for m in rows)
        if available == 4096:
            assert len(rows) == 2 and len(rows[0]["earlier"]) == 3


async def test_deep_history_finds_a_named_old_value_and_earliest_value_even_after_many_changes(
    runtime,
):
    key = message().key
    for i, text in enumerate(
        ["黑咖啡", "燕麦拿铁", "白开水", "伯爵茶", "卡布奇诺", "热牛奶", "鲜榨果汁"]
    ):
        source = (await runtime.ingest(message(text, event_id=f"old-{i}"))).record_id
        entry = RelationshipChange(
            **change(source, text, topic="饮品", action="progress" if i else "remember")
        )
        await runtime.store.save_memories(key, source, [], 1000 + i, changes=[entry])
    current = (await runtime.recall(key, "还记得以前的燕麦拿铁吗"))[0]
    assert current["quote"] == "鲜榨果汁"
    assert [m["quote"] for m in current["earlier"]] == ["燕麦拿铁", "卡布奇诺", "热牛奶"]
    earliest = (await runtime.recall(key, "最早的饮品是什么"))[0]
    assert earliest["earlier"][0]["quote"] == "黑咖啡"
    assert len(earliest["earlier"]) == 3


async def test_feelings_remain_personal_and_do_not_turn_into_shared_reconciliation(runtime):
    key = message().key
    await runtime.ingest(
        message("因为迟到，我很委屈", direction="outbound", origin="human", sender_id="self")
    )
    state = await runtime.store.conversation(key)
    await runtime.change_mode(key, "auto", state["revision"])
    await say(runtime, 1, "因为迟到，我很难过")
    await say(runtime, 2, "关于迟到，我现在释怀了")
    rows = await runtime.recall(key, "当时因为迟到的感受")
    assert {m["category"] for m in rows} == {"feeling"}
    actor = {m["subject"]: m for m in rows}
    assert actor["self"]["quote"] == "因为迟到，我很委屈" and "earlier" not in actor["self"]
    assert [row["quote"] for row in actor["peer"]["earlier"]] == ["因为迟到，我很难过"]
    assert not await runtime.recall(key, "我们一路走来都经历了什么")


async def test_failed_v3_upgrade_keeps_v2_usable_and_without_new_columns(db_config):
    settings = Settings(**db_config)
    schema = sql.Identifier(settings.database_schema)
    with psycopg.connect(db_config["database_url"]) as db:
        db.execute(sql.SQL("SET search_path TO {}").format(schema))
        for name in ("schema.sql", "002_relationship_memory.sql"):
            db.execute(files("bae_pilot.storage").joinpath(name).read_text())
        db.execute("CREATE TABLE relationship_timeline(unrelated text)")
    with pytest.raises(AppError, match="database_error"):
        await Store.open(settings, migrate=True)
    with psycopg.connect(db_config["database_url"]) as db:
        db.execute(sql.SQL("SET search_path TO {}").format(schema))
        assert db.execute("SELECT version FROM schema_version").fetchone() == (2,)
        assert not db.execute(
            "SELECT * FROM information_schema.columns WHERE table_schema=%s AND table_name='relationship_memories' AND column_name='on_timeline'",
            (settings.database_schema,),
        ).fetchall()
