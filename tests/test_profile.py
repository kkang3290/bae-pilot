"""Communication preferences come from the speaker, never the agent's guesses."""

import pytest

from bae_pilot.agents.schemas import RelationshipChange
from bae_pilot.domain import AppError
from tests.helpers import RecordingProvider, message, running
from tests.test_relationship_memory import change


async def say(r, name, text):
    accepted = await r.ingest(message(text, event_id=name))
    await r.drain()
    return accepted.record_id


def preferences(context):
    return context.get("relationship_profile", {}).get("preferences", [])


async def test_support_survives_restart_and_irrelevant_recent_preferences(db_config):
    key = message().key
    quote = "我难过的时候，希望你先听我说，别急着给建议"
    async with running(db_config, context_message_limit=1, semantic_retrieval="off") as r:
        source = await say(r, "listen", quote)
        await say(r, "drink", "我喜欢喝拿铁")
        await say(r, "food", "我喜欢吃苹果")
    provider = RecordingProvider()
    async with running(
        db_config, provider=provider, context_message_limit=1, semantic_retrieval="off"
    ) as r:
        await say(r, "upset", "工作上受了委屈")
        assert [role for role, _ in provider.calls] == [
            "understanding",
            "strategy",
            "talk",
            "review",
            "memory",
        ]
        for role, req in provider.calls:
            if role == "memory":
                assert "relationship_profile" not in req
                continue
            (item,) = preferences(req)
            assert (item["dimension"], item["quote"], item["source_event_id"]) == (
                "comfort",
                quote,
                source,
            )
            assert item["subject"] == "peer" and "source_time" in item
            assert not set(item) & {"memory_id", "scope", "content", "recorded_by", "terms"}
            assert quote not in str(req.get("relationship_memories", []))
        talk = next(req for role, req in provider.calls if role == "talk")
        assert "听" in talk["strategy"]["goal"]
        reply = (await r.store.outbox(key))[-1]["text"]
        assert "听" in reply and "？" not in reply and "建议" not in reply


async def test_temporary_override_across_whole_turn_does_not_overwrite_or_leak_old_preference(
    db_config,
):
    provider = RecordingProvider()
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        key = message().key
        await say(r, "listen", "我难过的时候，希望你先听我说，别急着给建议")
        provider.calls.clear()
        await r.ingest(message("今天很难过，这次请直接给我建议", event_id="today"))
        await r.ingest(message("在吗", event_id="followup"))
        await r.drain()
        reply = (await r.store.outbox(key))[-1]["text"]
        assert "办法" in reply
        for role, req in provider.calls:
            if role != "memory":
                assert not preferences(req)
                assert "先听我说" not in str(req.get("relationship_memories", []))
        await say(r, "after", "工作上受了委屈")
        assert "听" in (await r.store.outbox(key))[-1]["text"]
        await say(r, "update", "以后我难过的时候，请直接给我建议")
        acknowledgement = (await r.store.outbox(key))[-1]["text"]
        assert "明白" in acknowledgement and "着急" not in acknowledgement
        await say(r, "next", "工作上受了委屈")
        assert "办法" in (await r.store.outbox(key))[-1]["text"]
        records = (await r.store.relationship_profile(key))["preferences"]
        assert [m["quote"] for m in records] == ["以后我难过的时候，请直接给我建议"]
        assert len(await r.store.relationship_timeline(key, topic="安慰方式")) == 2


@pytest.mark.parametrize("action", ["remember", "progress", "retract"])
async def test_transient_source_even_when_model_clips_the_quote_does_not_replace_profile(
    db_config, action
):
    provider = RecordingProvider()
    async with running(db_config, provider=provider) as r:
        key = message().key
        await say(r, "listen", "我难过时，希望你先听我说")
        today = await r.ingest(message("这次请直接给我建议", event_id="today"))
        other = await r.ingest(message("我喜欢喝红茶", event_id="tea"))
        wrong = change(today.record_id, "直接给我建议", topic="安慰方式", action=action)
        provider.responses["memory"] = [
            {"changes": [wrong, change(other.record_id, "我喜欢喝红茶")]}
        ]
        await r.drain()
        assert {row["quote"] for row in await r.store.relationship_memories(key)} == {
            "我难过时，希望你先听我说",
            "我喜欢喝红茶",
        }
        assert (await r.store.latest_run(key))["status"] != "failed"
        if action != "retract":
            prior = (await r.store.relationship_profile(key))["preferences"][0]
            with pytest.raises(AppError, match="temporary_profile_preference"):
                await r.store.edit_relationship_memory(
                    key, RelationshipChange(**wrong), prior["memory_id"], r.clock()
                )


async def test_boundaries_and_conflict_are_scoped_to_the_relevant_context(db_config):
    provider = RecordingProvider()
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        key = message().key
        for i, text in enumerate(
            [
                "以后别主动提我的前任",
                "我难过时，希望你先听我说",
                "我们吵架时，先让我冷静一下",
                "我喜欢简短的回复",
            ]
        ):
            await say(r, f"profile{i}", text)
        rows = await r.store.relationship_profile(key)
        assert {m["dimension"] for m in rows["preferences"]} == {
            "comfort",
            "conflict",
            "boundary",
            "length",
        }
        provider.calls.clear()
        await say(r, "greeting", "你好")
        talk = provider.calls[0][1]
        assert {m["dimension"] for m in preferences(talk)} == {"length"}
        assert "前任" not in str(talk.get("relationship_memories", []))
        assert (await r.store.outbox(key))[-1]["text"] == "我在。"
        provider.calls.clear()
        await say(r, "conflict", "我们又吵架了，我很难过")
        assert "冷静" in (await r.store.outbox(key))[-1]["text"]
        assert {m["dimension"] for m in preferences(provider.calls[0][1])} == {"length", "conflict"}
        provider.calls.clear()
        await say(r, "boundary", "刚才碰见前任了")
        assert preferences(provider.calls[0][1])[0]["topic"] == "沟通边界/前任"
        assert "前任" not in (await r.store.outbox(key))[-1]["text"]


async def test_observations_are_rolling_per_speaker_and_exclude_bot_and_foreign_events(runtime):
    key = message().key
    for n in range(7):
        await say(runtime, str(n), "早呀😀")
    assert not (await runtime.store.relationship_profile(key))["observations"]
    await say(runtime, "eighth", "早呀😀")
    profile = await runtime.store.relationship_profile(key)
    assert profile["preferences"] == []
    assert profile["observations"] == [
        {"subject": "peer", "sample_size": 8, "median_chars": 3, "emoji_messages": 8}
    ]
    assert "早呀" not in str(profile)
    for n in range(31):
        await runtime.ingest(message("收到", event_id=f"new-{n}"))
    await runtime.drain()
    stats = (await runtime.store.relationship_profile(key))["observations"]
    assert stats == [{"subject": "peer", "sample_size": 30, "median_chars": 2, "emoji_messages": 0}]
    assert await runtime.store.relationship_profile(message(account_id="foreign").key) == {
        "preferences": [],
        "observations": [],
    }


async def test_sensitive_topic_cannot_come_back_in_other_long_term_quotes(db_config):
    provider = RecordingProvider()
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        await say(r, "note", "我们第一次谈起前任在杭州")
        await say(r, "avoid", "以后别主动提我的前任")
        await say(r, "later", "晚安")
        for query in ("早安", "还记得我们一路走来都经历了什么吗？"):
            provider.calls.clear()
            await say(r, query.encode().hex(), query)
            for role, req in provider.calls:
                if role != "memory":
                    assert "前任" not in str(req.get("relationship_memories", []))
                    assert "前任" not in str(preferences(req))
            assert "前任" not in (await r.store.outbox(message().key))[-1]["text"]


async def test_manual_speaker_is_not_the_peer_and_only_actual_writing_contributes_to_style(
    db_config,
):
    provider = RecordingProvider()
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        key = message().key
        for n in range(8):
            await r.ingest(
                message(
                    "我喜欢简短的回复" if not n else "收到",
                    event_id=f"human-{n}",
                    direction="outbound",
                    origin="human",
                    sender_id="self",
                )
            )
        state = await r.store.conversation(key)
        await r.change_mode(key, "auto", state["revision"])
        await say(r, "hello", "你好")
        provider.calls.clear()
        await say(r, "two", "早安")
        profile = await r.store.relationship_profile(key)
        assert [e["subject"] for e in profile["preferences"]] == ["self"]
        talk = provider.calls[0][1]
        assert not preferences(talk)
        assert talk["relationship_profile"]["observations"] == [
            {"subject": "self", "sample_size": 8, "median_chars": 2, "emoji_messages": 0}
        ]
        assert "我喜欢简短的回复" not in str(talk.get("relationship_memories", []))


@pytest.mark.parametrize(
    "negative",
    [
        "别给我建议",
        "我不希望你给我建议",
        "我不想你给我建议",
        "不要直接给我建议",
        "我只想让你听我说，不用帮我分析",
    ],
)
async def test_negative_request_never_becomes_advice(runtime, negative):
    await say(runtime, "no-advice", "我今天很难过，" + negative)
    reply = (await runtime.store.outbox(message().key))[-1]["text"]
    assert "听" in reply and "办法" not in reply
    assert not (await runtime.store.relationship_profile(message().key))["preferences"]


def test_projected_profile_shares_memory_budget_and_protects_current_turn():
    from bae_pilot.models.context import context_chars
    from tests.test_context import inputs, pack, raw

    entry = {
        "source_event_id": 1,
        "source_time": 1000,
        "topic": "安慰方式",
        "dimension": "comfort",
        "subject": "peer",
        "memory_id": 75,
        "secret": "do-not-expose",
        "quote": "我喜欢先听",
    }
    profile = {
        "preferences": [entry] * 9,
        "observations": [
            {
                "subject": "peer",
                "sample_size": 8,
                "median_chars": 12,
                "emoji_messages": 5,
                "secret": "do-not-expose",
            }
        ],
    }
    candidate = {
        **entry,
        "topic": "饮品",
        "category": "preference",
        "status": "active",
        "content": "红茶",
        "reported_by": "peer",
    }
    for budget in (1000, 1500, 5000, 32000):
        msg = raw(42, "原话" * 230)
        ctx = inputs([msg], relationship_profile=profile, relationship_memories=[candidate] * 8)
        result = pack(ctx, required_ids={42}, max_chars=budget)
        plain = pack(inputs([msg]), required_ids={42}, max_chars=budget)
        payload = result.payload
        assert payload["messages"] == [msg] and result.visible_source_ids == {42}
        assert result.stats["final_chars"] == context_chars(payload) <= budget
        assert result.stats["final_chars"] - plain.stats["final_chars"] <= min(budget // 4, 4096)
        assert len(preferences(payload)) + len(payload.get("relationship_memories", [])) <= 8
        assert "do-not-expose" not in str(payload) and "memory_id" not in str(payload)
        if budget == 32000:
            assert len(preferences(payload)) == 4


async def test_conflict_elsewhere_uses_comfort_and_not_the_couples_argument_rule(db_config):
    provider = RecordingProvider()
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        await say(r, "comfort", "我难过时，希望你先听我说")
        await say(r, "conflict", "我们吵架时，先让我冷静一下")
        provider.calls.clear()
        await say(r, "other", "今天我跟同事吵架了，心里好委屈")
        assert [p["dimension"] for p in preferences(provider.calls[0][1])] == ["comfort"]
        reply = (await r.store.outbox(message().key))[-1]["text"]
        assert "听" in reply and "冷静" not in reply


async def test_address_tone_and_emoji_preferences_reach_short_route_and_can_change(runtime):
    key = message().key
    for i, text in enumerate(["以后叫我小满", "我喜欢温柔的语气", "我喜欢你用表情", "早安"]):
        await say(runtime, f"style{i}", text)
    first = (await runtime.store.outbox(key))[-1]["text"]
    assert "小满" in first and "呀" in first and "😊" in first
    await say(runtime, "negative-address", "以后别叫我小满")
    await say(runtime, "negative-emoji", "我不喜欢你用表情")
    await say(runtime, "again", "早安")
    new = (await runtime.store.outbox(key))[-1]["text"]
    assert "小满" not in new and "😊" not in new and "呀" in new


async def test_boundary_keyword_requires_its_own_evidence(runtime):
    key = message().key
    source = (await runtime.ingest(message("别提工作了"))).record_id
    invalid = RelationshipChange(**change(source, "别提工作了", topic="沟通边界/旅行"))
    with pytest.raises(AppError, match="invalid_relationship_evidence"):
        await runtime.store.save_memories(key, source, [], runtime.clock(), changes=[invalid])
    assert not (await runtime.store.relationship_profile(key))["preferences"]


@pytest.mark.parametrize(
    ("topic", "full", "quote"),
    [
        ("安慰方式", "我难过时不希望你给我建议", "给我建议"),
        ("称呼", "以后不要叫我小满", "叫我小满"),
        ("表情习惯", "我不喜欢你用表情", "喜欢你用表情"),
    ],
)
async def test_clipping_a_negation_cannot_reverse_a_profile_preference(runtime, topic, full, quote):
    key = message().key
    source = (await runtime.ingest(message(full))).record_id
    incomplete = RelationshipChange(**change(source, quote, topic=topic))
    with pytest.raises(AppError, match="invalid_relationship_evidence"):
        await runtime.store.edit_relationship_memory(key, incomplete, None, runtime.clock())
    await runtime.drain()
    assert [p["quote"] for p in (await runtime.store.relationship_profile(key))["preferences"]] == [
        full
    ]
