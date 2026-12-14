"""Synthetic exchanges only. Exercise the same learning path as real manual replies."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from bae_pilot.config import Account, ConversationRule
from bae_pilot.domain import AppError
from tests.helpers import RecordingProvider, message, running
from tests.test_writing_style import ask, manual, resume

LIGHT = "我又赖床了哈哈"
CHOICE = "工资高和离家近，这两个工作怎么选？"
JOKES = [
    ("哈哈，又把饭烧焦了", "这不叫烧焦，这叫给米饭做美黑"),
    ("今天又迟到啦哈哈", "这哪是迟到，明明是压轴出场"),
    ("哈哈，我又在摸鱼", "这不叫摸鱼，这叫水产调研"),
    ("哈哈，我的私密暗号丢了", "这不是丢了，这是让它放个假"),
]
CHOICES = [
    (f"{item}怎么选？", "你更看重哪一点？\n把各自的利弊列出来看看")
    for item in ("房子", "学校", "手机", "座位")
]
STAMP = datetime(2026, 1, 1, tzinfo=UTC)


async def teach(r, exchanges, prefix="demo", **fields):
    for i, (peer, reply) in enumerate(exchanges):
        for j, part in enumerate(peer.split("\n")):
            await r.ingest(message(part, event_id=f"{prefix}-{i}-in-{j}", **fields))
        await manual(r, reply.split("\n"), prefix=f"{prefix}-{i}-out", **fields)


async def test_learns_from_handoff_bubbles_and_uses_only_matching_sequence_in_graph(db_config):
    key = message().key
    async with running(db_config) as r:
        await teach(r, JOKES + CHOICES)
        assert not await r.store.outbox(key)
        await resume(r)

    provider = RecordingProvider(review=[{"verdict": "revise", "reason": "更自然"}])
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        learned = await r.writing_style(key)
        patterns = learned["response_patterns"]
        assert patterns["sample_size"] == 8
        assert patterns["scenes"]["playful"]["humor"] == "一本正经地重新定义"
        assert patterns["scenes"]["choice"]["moves"] == ["问清取舍", "权衡利弊"]
        assert "私密暗号" not in str(learned)
        answer = await ask(r, "test", CHOICE)
        assert "更" in answer and "？" in answer
        roles = []
        for role, req in provider.calls:
            if role in ("strategy", "talk", "review"):
                roles.append(role)
                assert req["reply_pattern"] == {
                    "scene": "choice",
                    "moves": ["问清取舍", "权衡利弊"],
                }
            else:
                assert "reply_pattern" not in req
        assert roles == ["strategy", "talk", "review", "talk", "review"]
        provider.calls.clear()
        joke = await ask(r, "fun", LIGHT)
        assert "被窝" in joke and "私密暗号" not in joke
        assert next(req for role, req in provider.calls if role == "talk")["reply_pattern"] == {
            "scene": "playful",
            "humor": "一本正经地重新定义",
        }
        assert await r.writing_style(key) == learned


async def test_context_is_peer_only_and_real_replies_change_with_recent_behavior(runtime):
    await teach(runtime, JOKES + JOKES)
    key = message().key
    initial = await runtime.writing_style(key)
    assert initial["response_patterns"]["sample_size"] == 4
    await resume(runtime)
    first = await ask(runtime, "first", LIGHT)
    recent = [(f"哈哈，今天又晚了{i}分钟", f"换成我，估计得晚{i}个小时") for i in range(12)]
    await teach(runtime, recent, "recent")
    await resume(runtime)
    changed = await ask(runtime, "changed", LIGHT)
    assert first != changed and "睡过头" in changed
    patterns = (await runtime.writing_style(key))["response_patterns"]
    assert patterns["sample_size"] == 16
    assert patterns["scenes"]["playful"]["humor"] == "拿自己打趣"


async def test_no_pairing_across_non_human_events_time_gaps_handled_turns_or_scopes(db_config):
    key = message().key
    async with running(db_config) as r:
        await ask(r, "answered", "哈哈，已经被自动回复过")
        await manual(r, ["我也笑了"])
        for i, fields in enumerate(
            (
                {"origin": "unknown"},
                {"origin": "bot", "client_send_id": "unmatched"},
                {"client_send_id": "ambiguous"},
                {"message_type": "image"},
                {"conversation_type": "group"},
            )
        ):
            await r.ingest(message("哈哈", event_id=f"bot-in-{i}"))
            await manual(r, ["不合格"], prefix=f"not-me-{i}", **fields)
            await manual(r, ["这不叫复制，这叫引用"], prefix=f"too-late-{i}")
        for i, delay in enumerate((-1, 31)):
            await r.ingest(message("哈哈", occurred_at=STAMP, event_id=f"time-{i}"))
            await manual(
                r, ["我也是"], prefix=f"delay-{i}", occurred_at=STAMP + timedelta(minutes=delay)
            )
        await teach(r, [("验证码123456哈哈", "这不叫密码，这叫私密数字"), ("哈哈", "转发：一句话")])
        await teach(r, JOKES, "other", conversation_id="other")
        assert (await r.writing_style(key))["response_patterns"]["sample_size"] == 0
        await teach(r, JOKES, "ok")
        assert (await r.writing_style(key))["response_patterns"]["sample_size"] == 4
        marker = (await r.ingest(message("哈哈", event_id="cutoff"))).record_id
        await manual(r, ["换成我就睡大觉"], prefix="after")
    async with running(
        db_config, conversations=[ConversationRule(style_learning_after=marker)]
    ) as r:
        assert (await r.writing_style(key))["response_patterns"]["sample_size"] == 0
    async with running(db_config, accounts=[Account(self_id="replacement")]) as r:
        assert (await r.writing_style(key))["response_patterns"]["sample_size"] == 0


async def test_humor_needs_positive_evidence_and_yields_to_the_whole_turn(db_config):
    provider = RecordingProvider()
    async with running(db_config, provider=provider) as r:
        await teach(r, JOKES + [("我不开心\n哈哈", "这不叫生气，这叫蓄力")])
        patterns = (await r.writing_style(message().key))["response_patterns"]
        assert patterns["scenes"]["playful"]["sample_size"] == 4
        await resume(r)
        for i, trigger in enumerate(
            ("我家人住院了", "我们吵架了", "这次别开玩笑", "听我说就好", "认真点", "别贫嘴")
        ):
            provider.calls.clear()
            await r.ingest(message(trigger, event_id=f"first-{i}"))
            reply = await ask(r, f"last-{i}", LIGHT)
            assert "被窝" not in reply
            assert all("reply_pattern" not in req for _, req in provider.calls)
        await teach(r, [(f"哈哈，第{i}次", "还好吗") for i in range(8)], "plain")
        result = await r.writing_style(message().key)
        assert "humor" not in result["response_patterns"]["scenes"]["playful"]


def history_file(path, exchanges, **override):
    messages = []
    for peer, reply in exchanges:
        for speaker, text in [("peer", peer), ("self", reply)]:
            messages.append(
                {
                    "speaker": speaker,
                    "text": text,
                    "occurred_at": (STAMP + timedelta(seconds=len(messages))).isoformat(),
                }
            )
    body = {
        "channel": "mock",
        "account_id": "demo-account",
        "conversation_id": "demo-chat",
        "self_id": "self",
        "messages": messages,
        **override,
    }
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return ConversationRule(style_history_file=path)


async def test_local_history_warms_live_graph_without_replaying_or_exposing_samples(
    db_config, tmp_path
):
    alternative = [
        (f"{item}怎么选？", "先比较一下成本，再试一周看看")
        for item in ("房子", "学校", "手机", "座位")
    ]
    rule = history_file(tmp_path / "history.json", JOKES + alternative)
    provider = RecordingProvider()
    async with running(db_config, provider=provider, conversations=[rule]) as r:
        result = await r.writing_style(message().key)
        assert result["sample_size"] == 8 and result["latest_source_id"] is None
        assert result["response_patterns"]["scenes"]["choice"]["moves"] == ["权衡利弊", "小步试验"]
        assert not await r.store.outbox(message().key) and not provider.calls
        assert not await r.store.messages(message().key)
        assert "通勤" in await ask(r, "new", CHOICE)
        assert "私密暗号" not in str(provider.calls) and "美黑" not in str(result)
        await teach(r, JOKES, "same")
        combined = await r.writing_style(message().key)
        assert combined["response_patterns"]["sample_size"] == 8
        assert combined["sample_size"] == 8


async def test_wrong_or_invalid_export_is_rejected_privately_and_disabled_skips_file(
    db_config, tmp_path
):
    file = tmp_path / "history.json"
    for mismatch in (
        {"self_id": "someone"},
        {"conversation_id": "elsewhere"},
        {"messages": [{"text": "机密"}]},
    ):
        rule = history_file(file, JOKES, **mismatch)
        with pytest.raises(AppError, match="invalid_style_history") as exc:
            async with running(db_config, conversations=[rule]):
                pytest.fail("history subject must be checked at startup")
        assert "机密" not in str(exc.value) and exc.value.__context__ is None
    file.unlink()
    for updated in ({"style_learning": False}, {"style_learning_after": 1}):
        async with running(db_config, conversations=[rule.model_copy(update=updated)]) as r:
            assert not (await r.writing_style(message().key)).get("sample_size")


def test_pattern_is_optional_filtered_and_charged_to_context_budget():
    from bae_pilot.models.context import context_chars
    from tests.test_context import inputs, pack, raw

    hint = {"scene": "choice", "moves": ["问清取舍", "权衡利弊"], "sample_size": 50, "text": "机密"}
    ctx = inputs([raw(42, "当下" * 300)], reply_pattern=hint)
    for budget in (1000, 2000):
        result = pack(ctx, required_ids={42}, max_chars=budget)
        assert result.stats["final_chars"] == context_chars(result.payload) <= budget
        if budget == 1000:
            assert "reply_pattern" not in result.payload
        else:
            assert result.payload["reply_pattern"] == {
                "scene": "choice",
                "moves": ["问清取舍", "权衡利弊"],
            }
        assert result.visible_source_ids == {42}


def examples_from(exchanges):
    from bae_pilot import response_patterns

    return response_patterns.exchanges(
        (speaker, text, i)
        for i, (peer, reply) in enumerate(exchanges)
        for speaker, text in (("peer", peer), ("self", reply))
    )


def test_scene_support_is_independent_of_chatter_and_suppresses_bitter_laughs():
    from bae_pilot import response_patterns

    acting = [
        (f"爱卿，今日想吃{dish}", "臣遵旨，御膳房安排一下")
        for dish in ("包子", "饺子", "面条", "馄饨")
    ]
    chatter = [(f"到家第{i}天", "好啊") for i in range(160)]
    stats = response_patterns.learn(examples_from(JOKES + acting + chatter))
    assert stats["scenes"]["chat"]["sample_size"] == 32
    assert stats["scenes"]["banter"]["humor"] == "顺着设定接梗"
    assert stats["scenes"]["playful"]["humor_matches"] == 4
    for text in (
        "哈哈，今天被骂了",
        "哈哈我在强颜欢笑",
        "爱卿，朕失业了",
        "哈哈，你又不理我了",
        "哈哈，想让你认真听",
    ):
        hint = response_patterns.for_reply(
            {"response_patterns": stats}, [text], {"preferences": []}, ""
        )
        assert not hint, text


async def test_comfort_conflict_news_and_advice_do_not_share_moves_or_override_requests(db_config):
    sets = [
        ("好累啊", "抱抱你，我听着", "comfort", ["回应感受", "邀请倾诉"]),
        ("咱们又吵架了", "先缓一缓，你慢慢说", "conflict", ["先缓一缓", "邀请倾诉"]),
        ("拿到奖了", "太棒了，恭喜", "good_news", ["一起庆祝"]),
        (
            "这个怎么办",
            "具体是卡在哪一步？要不先试一次",
            "advice",
            ["澄清情况", "提出选项", "小步试验"],
        ),
    ]
    provider = RecordingProvider()
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        await teach(
            r, [(f"第{i}天，{text}", reply) for text, reply, _, _ in sets for i in range(4)]
        )
        await resume(r)
        for text, _, scene, moves in sets:
            provider.calls.clear()
            await ask(r, scene, text)
            req = next(req for role, req in provider.calls if role == "strategy")
            assert req["reply_pattern"] == {"scene": scene, "moves": moves}
        await ask(r, "pref", "我难过的时候，请直接给我建议")
        provider.calls.clear()
        assert "办法" in await ask(r, "care", "今天好累啊")
        assert all("reply_pattern" not in req for _, req in provider.calls)
        provider.calls.clear()
        assert "听" in await ask(r, "override", "这次不想听建议，听我说就好")
        assert all("reply_pattern" not in req for _, req in provider.calls)


def test_inconsistent_or_rare_sequences_do_not_invent_a_chain():
    from bae_pilot import response_patterns

    advice = [
        (f"{i}怎么办", reply)
        for i, reply in enumerate(
            [
                "具体是怎么了？先试试",
                "具体是怎么了？",
                "具体是怎么了？你更看重什么？",
                "具体是怎么了？先试试",
            ]
        )
    ]
    stats = response_patterns.learn(examples_from(advice))
    assert stats["scenes"]["advice"]["moves"] == ["澄清情况"]
    assert "moves" not in response_patterns.learn(examples_from(advice[:3]))["scenes"]["advice"]


def test_local_file_keeps_rare_patterns_validates_order_and_blocks_other_speakers(tmp_path):
    from bae_pilot import response_patterns, style_history

    file = tmp_path / "local.json"
    history_file(file, JOKES + [(f"普通话题{i}", "嗯") for i in range(270)])
    history = style_history.read(file)
    patterns = response_patterns.learn((), history.patterns)
    assert patterns["scenes"]["playful"]["sample_size"] == 4
    assert "私密暗号" not in repr(history)
    full = json.loads(file.read_text())
    lines = full["messages"][:8]
    lines.insert(1, {**lines[0], "speaker": "other"})
    history_file(file, [], messages=lines)
    assert len(style_history.read(file).patterns) == 3
    for invalid in (lines[::-1], [{**lines[0], "occurred_at": "2026-01-01T12:00:00"}], []):
        history_file(file, [], messages=invalid)
        with pytest.raises(AppError, match="invalid_style_history"):
            style_history.read(file)
    file.write_bytes(b" " * (style_history.MAX_BYTES + 1))
    with pytest.raises(AppError, match="invalid_style_history"):
        style_history.read(file)


@pytest.mark.parametrize(
    "text",
    [
        "工资高和离家近怎么选？别问我更看重什么",
        "先不要分析，我就想吐槽一下，哈哈",
        "哈哈，别开这种玩笑",
        "我没拿到奖，哈哈",
        "哈哈，面试没通过了",
        "在下雨，带伞了嘛",
        "我根本没有升职",
        "哈哈，我说的是认真的",
    ],
)
def test_negated_success_and_ambiguous_cues_are_not_used_to_joke_or_celebrate(text):
    from bae_pilot import response_patterns

    overrides = {
        "playful": {"humor": "夸张到荒诞"},
        "banter": {"humor": "顺着设定接梗"},
        "good_news": {"moves": ["一起庆祝"]},
        "choice": {"moves": ["问清取舍"]},
    }
    assert (
        response_patterns.for_reply(
            {"response_patterns": {"scenes": overrides}}, [text], {"preferences": []}, ""
        )
        is None
    )


def test_negative_suggestions_and_own_opinions_never_become_a_sequence_of_questions():
    from bae_pilot import response_patterns

    samples = [(f"这两款{i}怎么选？", "我更喜欢蓝色，不用比较成本，也别试一周了") for i in range(4)]
    result = response_patterns.learn(examples_from(samples))
    assert "moves" not in result["scenes"]["choice"]


async def test_deadpan_humor_needs_its_own_evidence_when_the_peer_does_not_laugh(db_config):
    provider = RecordingProvider()
    async with running(db_config, provider=provider, context_message_limit=1) as r:
        await teach(r, JOKES)
        await resume(r)
        prompt = "我又坐过站了"
        await ask(r, "before", prompt)
        assert all("reply_pattern" not in req for _, req in provider.calls)
        await teach(
            r,
            [
                ("今天又赖床了", "这不叫赖床，这叫睡眠投资"),
                ("我把衣服穿反了", "这哪是穿反，明明是让里子也晒晒太阳"),
                ("我又睡过头了", "这不是睡过头，这是给闹钟放假"),
                ("又把面包烤糊了", "这不是烤糊，这是黑金配色"),
            ],
            "dry",
        )
        await resume(r)
        provider.calls.clear()
        reply = await ask(r, "after", prompt)
        assert "下一站" in reply
        assert (
            next(req for role, req in provider.calls if role == "talk")["reply_pattern"]["scene"]
            == "mishap"
        )
        for i, text in enumerate(
            (
                "我又坐过站了，怎么办",
                "我又坐过站了，错过了面试",
                "我又坐过站了，快急哭了",
                "坐过站了，别开玩笑",
                "到家了",
            )
        ):
            provider.calls.clear()
            await ask(r, f"serious-{i}", text)
            assert all("reply_pattern" not in req for _, req in provider.calls)
