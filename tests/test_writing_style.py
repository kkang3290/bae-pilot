"""Synthetic handwritten samples only. No external requests or account data."""

from copy import deepcopy

from bae_pilot.config import ConversationRule
from tests.helpers import RecordingProvider, message, running

SUBJECTS = [
    "我刚下班",
    "路上有点堵",
    "马上回来",
    "刚吃过饭",
    "我记住了",
    "睡个午觉",
    "出门买花",
    "风好大",
]
CASUAL = [f"嗯嗯\n{s}呀～🌷" for s in SUBJECTS]


async def manual(r, samples, prefix="manual", **fields):
    events = []
    for i, text in enumerate(samples):
        event = message(
            text,
            **{
                "sender_id": "self",
                "direction": "outbound",
                "origin": "human",
                "event_id": f"{prefix}-{i}",
                **fields,
            },
        )
        await r.ingest(event)
        events.append(event)
    return events


async def resume(r):
    key = message().key
    state = await r.store.conversation(key)
    assert state["mode"] == "handoff"
    await r.change_mode(key, "auto", state["revision"])


async def ask(r, name, text):
    await r.ingest(message(text, event_id=name))
    await r.drain()
    return (await r.store.outbox(message().key))[-1]["text"]


async def test_style_changes_real_reply_after_manual_handoff_and_survives_restart(db_config):
    key = message().key
    async with running(db_config, context_message_limit=1) as r:
        samples = await manual(r, CASUAL)
        assert (await r.ingest(samples[-1])).duplicate
        assert not await r.store.outbox(key)
        await resume(r)
    provider = RecordingProvider()
    async with running(db_config, context_message_limit=1, provider=provider) as r:
        reply = await ask(r, "ping", "在吗")
        assert reply == "嗯嗯\n我在呀～🌷"
        assert [role for role, _ in provider.calls] == ["talk", "memory"]
        style = provider.calls[0][1]["writing_style"]
        assert style["scene"] == "chat" and style["sample_size"] == 8
        assert style["openings"] == ["嗯嗯"] and style["particles"] == ["呀"]
        assert style["separator"] == "newline" and style["ending"] == "～"
        assert style["emojis"] == ["🌷"]
        assert not any(phrase in str(style) for phrase in SUBJECTS)
        assert not {"record_id", "sender_id", "scope", "latest_source_id"} & style.keys()
        assert "writing_style" not in provider.calls[1][1]
        before = await r.writing_style(key)
        for i in range(9):
            await ask(r, f"bot-{i}", "早安")
        assert await r.writing_style(key) == before


async def test_insufficient_evidence_and_invalid_origins_do_not_personalize(runtime):
    key = message().key
    await manual(runtime, CASUAL[:7])
    await manual(runtime, ["好呀"], prefix="unknown", origin="unknown")
    await manual(runtime, ["好呀"], prefix="bot", origin="bot", client_send_id="unbound")
    await manual(runtime, ["好呀"], prefix="ambiguous", client_send_id="linked")
    await manual(runtime, ["好呀"], prefix="group", conversation_type="group")
    await manual(runtime, ["好呀"], prefix="media", message_type="image")
    await manual(
        runtime,
        [
            "嗯嗯验证码123456呀～",
            "嗯嗯 https://example.test 呀～",
            "转发：收到呀～",
            "「嗯嗯，私密原话呀～」",
        ],
        prefix="excluded",
    )
    await manual(runtime, CASUAL, prefix="other", conversation_id="other")
    profile = await runtime.writing_style(key)
    assert profile["sample_size"] == 7 and profile["state"] == "learning"
    assert profile["scenes"] == {}
    await resume(runtime)
    assert await ask(runtime, "ping", "在吗") == "我在，想聊什么？"


async def test_newer_habits_replace_old_ones_without_clearing_the_database(runtime):
    key = message().key
    await manual(runtime, CASUAL * 3)
    first = await runtime.writing_style(key)
    assert first["scenes"]["chat"]["particles"] == ["呀"]
    await manual(runtime, [f"好嘞，{s}啦！" for s in SUBJECTS] * 2, prefix="new")
    updated = await runtime.writing_style(key)
    assert updated["sample_size"] == 40
    assert updated["scenes"]["chat"]["particles"][0] == "啦"
    assert updated["scenes"]["chat"]["ending"] == "！"
    await resume(runtime)
    assert await ask(runtime, "ping", "在吗") == "好嘞，我在啦！"


async def test_scene_selection_uses_the_whole_turn_and_never_leaks_chatter_into_comfort(db_config):
    provider = RecordingProvider(
        review=[{"verdict": "revise", "reason": "重写"}, {"verdict": "pass"}]
    )
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        await manual(r, [f"哈哈哈 {s}呀～😂" for s in SUBJECTS])
        await manual(r, [f"嗯嗯，我在听呢，{s}呢" for s in SUBJECTS[:5]], prefix="care")
        await resume(r)
        await r.ingest(message("工作上受了委屈，听我说就好", event_id="sad"))
        reply = await ask(r, "follow", "在吗")
        assert "听" in reply and "呢" in reply and "哈" not in reply and "😂" not in reply
        style_roles = []
        for role, req in provider.calls:
            if role in ("talk", "review"):
                style_roles.append(role)
                style = req["writing_style"]
                assert style["scene"] == "comfort" and style["sample_size"] == 5
                assert "哈哈哈" not in str(style) and "😂" not in str(style)
            else:
                assert "writing_style" not in req
        assert style_roles == ["talk", "review", "talk", "review"]
        provider.calls.clear()
        await ask(r, "conflict", "我们又吵架了")
        assert all("writing_style" not in req for _, req in provider.calls)


async def test_disabled_and_after_cutoff_do_not_train_from_the_old_messages(db_config):
    key = message().key
    async with running(db_config) as r:
        await manual(r, CASUAL)
        marker = (await r.writing_style(key))["latest_source_id"]
        await resume(r)
    provider = RecordingProvider()
    async with running(
        db_config, provider=provider, conversations=[ConversationRule(style_learning=False)]
    ) as r:
        assert (await r.writing_style(key))["state"] == "disabled"
        assert await ask(r, "off", "在吗") == "我在，想聊什么？"
        assert all("writing_style" not in req for _, req in provider.calls)
    async with running(
        db_config, conversations=[ConversationRule(style_learning_after=marker)]
    ) as r:
        assert (await r.writing_style(key))["sample_size"] == 0
        await manual(r, ["好嘞，" + s + "啦！" for s in SUBJECTS], prefix="fresh")
        await resume(r)
        assert await ask(r, "new", "在吗") == "好嘞，我在啦！"


async def test_explicit_style_and_current_requests_take_precedence(db_config):
    provider = RecordingProvider()
    async with running(
        db_config, provider=provider, conversations=[ConversationRule(style="自然，不用表情")]
    ) as r:
        await manual(r, CASUAL)
        await resume(r)
        assert "🌷" not in await ask(r, "no-emoji", "在吗")
        assert "🌷" not in str(provider.calls[0][1].get("writing_style"))
        provider.calls.clear()
        await ask(r, "override", "今天请正式一点，不要语气词")
        assert all("writing_style" not in req for _, req in provider.calls)


def test_style_is_optional_never_adds_evidence_and_does_not_overflow_context():
    from bae_pilot.models.context import context_chars
    from tests.test_context import inputs, pack, raw

    style = {
        "scene": "chat",
        "sample_size": 15,
        "openings": ["嗯嗯"],
        "particles": ["呀"],
        "secret": "private-field",
    }
    for budget in (1000, 2000, 32000):
        ctx = inputs([raw(42, "当下" * 290)], writing_style=style)
        before = deepcopy(ctx)
        result = pack(ctx, required_ids={42}, max_chars=budget)
        assert result.visible_source_ids == {42} and result.payload["messages"] == ctx["messages"]
        assert result.stats["final_chars"] == context_chars(result.payload) <= budget
        assert "private-field" not in str(result.payload) and ctx == before
        if budget == 1000:
            assert "writing_style" not in result.payload
        else:
            assert result.payload["writing_style"]["particles"] == ["呀"]


async def test_usual_comfort_words_are_grounded_and_never_used_as_a_new_fact(db_config):
    provider = RecordingProvider()
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        await manual(r, [f"不着急，你慢慢讲，{s}呢" for s in SUBJECTS])
        await resume(r)
        answer = await ask(r, "confide", "工作上受了委屈，想找你说说，听我说就好")
        voice = next(req["writing_style"] for role, req in provider.calls if role == "talk")
        assert "你慢慢讲" in voice["phrasing"]
        assert "你慢慢讲" in answer
        assert all(s not in answer for s in SUBJECTS)
        assert all(
            "writing_style" not in req
            for role, req in provider.calls
            if role not in ("talk", "review")
        )


async def test_partner_preferences_and_mixed_sad_messages_suppress_learned_emoji_and_laughter(
    db_config,
):
    provider = RecordingProvider()
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        await manual(r, CASUAL + ["哈哈哈 " + s + "呀～😂" for s in SUBJECTS])
        await resume(r)
        await ask(r, "no-emojis", "我不喜欢你用表情")
        provider.calls.clear()
        assert "🌷" not in await ask(r, "ping", "在吗")
        assert "emojis" not in provider.calls[0][1]["writing_style"]
        provider.calls.clear()
        await ask(r, "serious", "哈哈，我家里人住院了")
        assert not any("哈哈" in str(req.get("writing_style", {})) for _, req in provider.calls)


async def test_markers_require_repeated_evidence_and_sample_window_is_bounded(runtime):
    key = message().key
    await manual(runtime, ["好嘞，" + s + "啦！" for s in SUBJECTS] * 3)
    await manual(runtime, ["专有词小暗号" + s for s in SUBJECTS] * 16, prefix="overwritten")
    profile = await runtime.writing_style(key)
    assert profile["sample_size"] == 128 and "好嘞" not in str(profile)
    assert "专有词小暗号" not in str(profile)
    await manual(runtime, ["收到，刚出门呀🌷"] * 2, prefix="rare")
    result = await runtime.writing_style(key)
    assert all(v not in str(result) for v in ("收到", "🌷", "刚出门"))
    result["scenes"].clear()
    assert "chat" in (await runtime.writing_style(key))["scenes"]


async def test_rebinding_self_id_never_learns_from_former_account(db_config):
    from bae_pilot.config import Account

    async with running(db_config) as r:
        await manual(r, CASUAL)
        assert (await r.writing_style(message().key))["state"] == "ready"
        await resume(r)
        await ask(r, "anchor", "在吗")
        assert (await r.store.relationship_profile(message().key))["observations"][0][
            "subject"
        ] == "self"
    async with running(db_config, accounts=[Account(self_id="replacement")]) as r:
        assert (await r.writing_style(message().key))["sample_size"] == 0
        assert not (await r.store.relationship_profile(message().key))["observations"]


async def test_cutoff_applies_to_old_profile_statistics_and_supports_fresh_habits(db_config):
    key = message().key
    async with running(db_config) as r:
        await manual(r, CASUAL)
        await resume(r)
        await ask(r, "one", "在吗")
        marker = (await r.writing_style(key))["latest_source_id"]
    for rule in (
        ConversationRule(style_learning=False),
        ConversationRule(style_learning_after=marker),
    ):
        async with running(db_config, conversations=[rule]) as r:
            assert not (await r.store.relationship_profile(key))["observations"]
            if rule.style_learning:
                await manual(r, ["早呀"] * 8, prefix="recent")
                await resume(r)
                await ask(r, "two", "早安")
                (current,) = (await r.store.relationship_profile(key))["observations"]
                assert current["median_chars"] == 2 and current["sample_size"] == 8


async def test_playful_style_only_applies_to_a_lighthearted_exchange(runtime):
    neutral = await ask(runtime, "first", "哈哈哈")
    assert "最让你在意" not in neutral
    await manual(runtime, [f"嘿嘿，{s}呀😂" for s in SUBJECTS])
    await resume(runtime)
    reply = await ask(runtime, "after", "哈哈哈")
    assert "嘿嘿" in reply and "😂" in reply
    serious = await ask(runtime, "serious", "我很委屈，听我说就好")
    assert "嘿嘿" not in serious and "😂" not in serious
