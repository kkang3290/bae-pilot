"""Model-boundary contracts: exact input, evidence, and bounded whole-message folding."""

import json
from copy import deepcopy

import pytest

from bae_pilot.agents.graph import ConversationGraph
from bae_pilot.agents.schemas import ReviewResult, TalkResult, UnderstandingResult
from bae_pilot.config import Settings
from bae_pilot.domain import AppError
from bae_pilot.models.context import messages_lower_bound
from tests.helpers import RecordingProvider, inputs, pack, raw


def test_small_input_keeps_verbatim_messages_and_projects_private_fields():
    original = inputs(
        [{**raw(1, '中😀 "quoted"\\\n'), "sender_id": "private-person"}, raw(2, "谢谢")],
        channel="private-channel",
        account_id="private-account",
        run_id="private-run",
        queued_event_ids=[2],
    )
    before = deepcopy(original)
    prepared = pack(original, required_ids={2}, max_chars=2000)
    assert prepared.payload["messages"] == [raw(1, '中😀 "quoted"\\\n'), raw(2, "谢谢")]
    assert prepared.visible_source_ids == {1, 2}
    assert prepared.payload["coverage"]["folded_messages"] == 0
    assert not {"channel", "account_id", "run_id", "queued_event_ids"} & prepared.payload.keys()
    assert original == before
    assert prepared.stats["final_chars"] == len(json.dumps(prepared.payload, ensure_ascii=False))


def test_pressure_folds_oldest_whole_messages_but_preserves_all_memories():
    memories = [
        {"kind": kind, "content": "明确要求不使用某个称呼", "source_event_ids": [99]}
        for kind in ("statement", "summary", "inference")
    ]
    original = inputs([raw(i, "旧" * 500) for i in (1, 2, 3)] + [raw(4, "谢谢")], memories=memories)
    before = deepcopy(original)
    prepared = pack(original, required_ids={4}, max_chars=1800)
    assert [m["record_id"] for m in prepared.payload["messages"]] == [3, 4]
    assert prepared.payload["messages"][0]["text"] == "旧" * 500
    assert prepared.payload["memories"] == memories
    assert prepared.payload["coverage"]["folded_messages"] == 2
    assert prepared.payload["coverage"]["folded_id_bounds"] == [1, 2]
    assert prepared.stats["original_chars"] == len(
        json.dumps(
            {
                **original,
                "coverage": {
                    "selection": "recent_window+queued+latest_outbound",
                    "candidate_messages": 4,
                    "retained_messages": 4,
                    "folded_messages": 0,
                    "folded_id_bounds": None,
                },
            },
            ensure_ascii=False,
        )
    )
    assert len(json.dumps(prepared.payload, ensure_ascii=False)) <= 1440
    assert original == before


def test_necessary_skeleton_above_target_keeps_history_that_still_fits_hard_limit():
    original = inputs([raw(1, "旧" * 500), raw(2, "前一句"), raw(3, "当" * 1200)])
    prepared = pack(original, required_ids={3}, max_chars=1800)
    assert [m["record_id"] for m in prepared.payload["messages"]] == [2, 3]
    assert 1440 < len(json.dumps(prepared.payload, ensure_ascii=False)) <= 1800


def test_fact_sources_remain_visible_to_later_roles_even_when_oldest():
    original = inputs([raw(i, "旧" * 500) for i in (1, 2, 3)] + [raw(4, "当前")])
    state = {
        "understanding": UnderstandingResult(
            facts=[{"statement": "对方此前的陈述", "source_event_ids": [1]}]
        ).model_dump()
    }
    prepared = pack(original, role="strategy", state=state, required_ids={4}, max_chars=1800)
    assert {1, 4} <= prepared.visible_source_ids
    assert prepared.payload["understanding"] == state["understanding"]
    assert prepared.payload["messages"][0] == raw(1, "旧" * 500)
    assert len(json.dumps(prepared.payload, ensure_ascii=False)) <= 1800


def test_required_context_cannot_be_truncated_to_fit():
    with pytest.raises(AppError, match="context_too_large"):
        pack(inputs([raw(1, "当前" * 1000)]), required_ids={1}, max_chars=1000)


def test_missing_required_source_cannot_be_replaced_with_a_pointer():
    with pytest.raises(AppError, match="invalid_context_sources"):
        pack(inputs([raw(2, "当前")]), required_ids={1, 2})


def test_hard_budget_includes_coverage_metadata_and_accepts_exact_boundary():
    context = inputs([raw(1, '"\\\n中😀' * 100)])
    prepared = pack(context, required_ids={1}, max_chars=10000)
    actual_chars = len(json.dumps(prepared.payload, ensure_ascii=False))
    assert pack(context, required_ids={1}, max_chars=actual_chars).payload == prepared.payload
    with pytest.raises(AppError, match="context_too_large"):
        pack(context, required_ids={1}, max_chars=actual_chars - 1)


@pytest.mark.parametrize("text", ["中", "😀", '"\\\n\t\b', "é", " "])
@pytest.mark.parametrize("count", [0, 1, 201])
def test_preflight_lower_bound_never_exceeds_actual_message_array(text, count):
    messages = [raw(10**18 + i, text) for i in range(count)]
    actual_chars = len(json.dumps(messages, ensure_ascii=False))
    assert messages_lower_bound(count, count * len(text)) <= actual_chars


async def test_short_upgrade_does_not_leak_old_draft_to_specialists_or_new_talk():
    provider = RecordingProvider(talk=[TalkResult(reply="old-private-draft", requires_deep=True)])
    result = await ConversationGraph(provider, Settings()).run(
        inputs(
            [{**raw(1, "你好"), "sender_id": "private-person"}],
            queued_event_ids=[1],
            channel="private-channel",
            account_id="private-account",
            run_id="private-run",
        )
    )
    assert "private-person" not in json.dumps(provider.calls, ensure_ascii=False)
    assert all(
        not {"channel", "account_id", "run_id", "queued_event_ids"} & ctx.keys()
        for _, ctx in provider.calls
    )
    assert result.trace == ["talk", "understanding", "strategy", "talk", "review", "validate"]
    assert result.reply != "old-private-draft"
    assert [
        set(ctx) & {"understanding", "strategy", "talk", "review"} for _, ctx in provider.calls
    ] == [
        set(),
        set(),
        {"understanding"},
        {"understanding", "strategy"},
        {"understanding", "strategy", "talk"},
    ]
    assert "old-private-draft" not in json.dumps(provider.calls[1:], ensure_ascii=False)


@pytest.mark.parametrize(
    ("texts", "calls"),
    [
        (["你好！"], 1),
        (["嗨", "在吗？"], 1),
        (["在吗？我有点难受"], 4),
        (["在吗？？？"], 4),
        (["你好", "我以为你忘了", "谢谢"], 4),
    ],
)
async def test_route_considers_only_current_texts_without_changing_them(texts, calls):
    provider = RecordingProvider()
    current = [raw(i, text) for i, text in enumerate(texts, start=5)]
    ids = [m["record_id"] for m in current]
    result = await ConversationGraph(provider, Settings()).run(
        inputs(
            [raw(1, "上次你没回我"), *current, raw(10, "上轮回执", direction="outbound")],
            queued_event_ids=ids,
            outbound_anchor_id=10,
        )
    )
    assert result.status == "reply" and result.model_calls == calls
    for _, request in provider.calls:
        assert request["current_turn_ids"] == ids
        assert request["messages"][1:-1] == current


async def test_direct_graph_without_queue_metadata_conservatively_routes_all_inbound():
    provider = RecordingProvider()
    result = await ConversationGraph(provider, Settings()).run(
        inputs([raw(1, "我很失望"), raw(3, "在听", direction="outbound"), raw(4, "在吗")])
    )
    assert result.model_calls == 4
    assert provider.calls[0][1]["current_turn_ids"] == [1, 4]


@pytest.mark.parametrize("queued", [[], [2, 2], [1], [2, 99]])
async def test_invalid_turn_cannot_send_historical_or_outbound_messages_to_provider(queued):
    provider = RecordingProvider()
    with pytest.raises(AppError, match="invalid_context_sources"):
        await ConversationGraph(provider, Settings()).run(
            inputs([raw(1, "历史", direction="outbound"), raw(2, "你好")], queued_event_ids=queued)
        )
    assert not provider.calls


async def test_rewrite_uses_feedback_but_review_never_gets_its_previous_verdict():
    provider = RecordingProvider(
        review=[ReviewResult(verdict="revise", reason="请先澄清"), ReviewResult(verdict="pass")]
    )
    result = await ConversationGraph(provider, Settings(max_context_chars=2200)).run(
        inputs([raw(1, "旧" * 3000), raw(2, "我们需要谈谈")], queued_event_ids=[2])
    )
    assert result.status == "reply" and result.model_calls == 6
    for _, request in provider.calls:
        assert request["current_turn_ids"] == [2]
        assert request["messages"] == [raw(2, "我们需要谈谈")]
        assert len(json.dumps(request, ensure_ascii=False)) <= 2200
    rewrite_request = provider.calls[4][1]
    assert rewrite_request["review"]["reason"] == "请先澄清"
    assert "talk" in rewrite_request
    assert "review" not in provider.calls[5][1]


@pytest.mark.parametrize("source_id", [1, 99, 100000])
async def test_fact_evidence_is_checked_against_packed_input_not_full_candidates(source_id):
    provider = RecordingProvider(
        understanding=[
            UnderstandingResult(
                facts=[{"statement": "未展示原文的信息", "source_event_ids": [source_id]}]
            )
        ]
    )
    graph = ConversationGraph(provider, Settings(max_context_chars=1200))
    with pytest.raises(AppError, match="invalid_fact_evidence"):
        await graph.run(
            inputs(
                [raw(1, "旧" * 3000), raw(2, "需要谈谈")],
                queued_event_ids=[2],
                memories=[{"kind": "summary", "content": "历史摘要", "source_event_ids": [99]}],
            )
        )
    assert [role for role, _ in provider.calls] == ["understanding"]
    assert [m["record_id"] for m in provider.calls[0][1]["messages"]] == [2]


async def test_reply_anchor_cannot_be_folded_to_make_an_oversized_turn_fit():
    provider = RecordingProvider()
    graph = ConversationGraph(provider, Settings(max_context_chars=1800))
    with pytest.raises(AppError, match="context_too_large"):
        await graph.run(
            inputs(
                [raw(1, "已发" * 600, direction="outbound"), raw(2, "当" * 600)],
                queued_event_ids=[2],
                outbound_anchor_id=1,
            )
        )
    assert provider.calls == []


def test_context_statistics_do_not_log_sensitive_input(caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="bae_pilot.models.context"):
        prepared = pack(
            inputs([raw(1, "private-message-sentinel")], style="private-style-sentinel"),
            required_ids={1},
            max_chars=2000,
        )
    record = caplog.records[-1]
    assert record.final_chars == len(json.dumps(prepared.payload, ensure_ascii=False))
    assert record.retained_messages == 1 and record.folded_messages == 0
    assert "private-message-sentinel" not in str(record.__dict__)
    assert "private-style-sentinel" not in str(record.__dict__)


async def test_oversized_required_input_never_reaches_provider():
    provider = RecordingProvider()
    graph = ConversationGraph(provider, Settings(max_context_chars=1000))
    with pytest.raises(AppError, match="context_too_large"):
        await graph.run(inputs([raw(1, "当前" * 1000)], queued_event_ids=[1]))
    assert provider.calls == []


@pytest.mark.parametrize(
    ("provider_name", "mode", "start"),
    [
        ("anthropic", "auto", ["plan"]),
        ("anthropic", "separate", ["understanding", "strategy"]),
        ("fake", "combined", ["plan"]),
    ],
)
async def test_planning_modes_keep_independent_review(provider_name, mode, start):
    provider = RecordingProvider()
    settings = Settings(provider=provider_name, planning_mode=mode)
    result = await ConversationGraph(provider, settings).run(inputs([raw(1, "我有些失望")]))
    assert result.status == "reply"
    assert result.trace == [*start, "talk", "review", "validate"]
    assert result.model_calls == len(start) + 2 == len(provider.calls)
    assert provider.calls[-1][1]["understanding"]["facts"][0]["source_event_ids"] == [1]
    assert provider.calls[-1][1]["strategy"]["goal"]


async def test_combined_rewrite_and_escalation_keep_private_draft_out_of_planning():
    provider = RecordingProvider(
        talk=[TalkResult(reply="private-draft", requires_deep=True)],
        review=[ReviewResult(verdict="revise")],
    )
    result = await ConversationGraph(provider, Settings(planning_mode="combined")).run(
        inputs([raw(1, "你好")])
    )
    assert result.trace == ["talk", "plan", "talk", "review", "talk", "review", "validate"]
    assert "private-draft" not in str(provider.calls[1:])
    assert result.status == "reply"


async def test_combined_plan_rejects_unknown_evidence_and_missing_strategy():
    for plan, code in [
        (
            {
                "understanding": {"facts": [{"statement": "无依据", "source_event_ids": [9]}]},
                "strategy": {"goal": "倾听"},
            },
            "invalid_fact_evidence",
        ),
        ({"understanding": {}}, "invalid_model_output"),
    ]:
        provider = RecordingProvider(plan=[plan])
        with pytest.raises(AppError, match=code):
            await ConversationGraph(provider, Settings(planning_mode="combined")).run(
                inputs([raw(1, "我有些失望")])
            )
        assert [r for r, _ in provider.calls] == ["plan"]


async def test_combined_handoff_and_oversized_drafts_stop_before_review():
    settings = Settings(planning_mode="combined", max_reply_chars=2)
    for provider, reason, calls in [
        (
            RecordingProvider(plan=[{"understanding": {"needs_handoff": True}}]),
            "needs_human_context",
            1,
        ),
        (RecordingProvider(talk=[TalkResult(reply="超长了")]), "invalid_reply_length", 2),
    ]:
        result = await ConversationGraph(provider, settings).run(inputs([raw(1, "我有些失望")]))
        assert (result.status, result.reply, result.reason, result.model_calls) == (
            "handoff",
            "",
            reason,
            calls,
        )
        assert "review" not in result.trace


async def test_combined_path_never_sends_without_review_when_budget_runs_out():
    provider = RecordingProvider()
    with pytest.raises(AppError, match="model_budget_exhausted"):
        await ConversationGraph(
            provider, Settings(planning_mode="combined", model_max_calls=2)
        ).run(inputs([raw(1, "我有些失望")]))
    assert [r for r, _ in provider.calls] == ["plan", "talk"]
