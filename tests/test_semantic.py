"""Synthetic retrieval checks. No network downloads during tests."""

from pathlib import Path

import pytest

from bae_pilot.agents.schemas import RelationshipChange
from bae_pilot.domain import AppError
from tests.helpers import RecordingProvider, message, running

MODEL_DIR = Path(".runtime/bge-small-zh-v1.5")


@pytest.fixture
def local_bge():
    if not MODEL_DIR.is_dir():
        pytest.skip("run baepilot setup-semantic to exercise the real local ONNX weights")
    pytest.importorskip("onnxruntime")
    pytest.importorskip("tokenizers")


async def seed(r, topic, text, *, category="experience", subject="shared", account="demo-account"):
    event = message(text, event_id=f"source-{topic.encode().hex()}", account_id=account)
    received = await r.ingest(event)
    change = RelationshipChange(
        category=category,
        subject=subject,
        topic=topic,
        content=text,
        quote=text,
        source_event_id=received.record_id,
        action="remember",
    )
    return await r.store.edit_relationship_memory(event.key, change, None, r.clock())


async def test_paraphrase_finds_old_trip_among_other_firsts_after_restart(db_config, local_bge):
    async with running(db_config) as r:
        await seed(r, "第一次旅行", "我们第一次旅行去了杭州")
        for topic, place in [
            ("第一次合照", "大学"),
            ("第一次做饭", "厨房"),
            ("第一次见面", "车站"),
            ("第一次约会", "咖啡馆"),
            ("第一次听歌", "海边"),
            ("第一次读书", "图书馆"),
            ("第一次吃饭", "食堂"),
            ("第一次看电影", "影院"),
            ("第一次滑冰", "公园"),
        ]:
            await seed(r, topic, f"我们{topic}在{place}")
        await r.drain()
    provider = RecordingProvider()
    async with running(
        db_config, provider=provider, context_message_limit=1, semantic_retrieval="required"
    ) as r:
        key = message().key
        await r.ingest(message("还记得我们第一次一起出去玩的时候吗？", event_id="question"))
        await r.drain()
        assert "杭州" in (await r.store.outbox(key))[-1]["text"]
        for role, context in provider.calls:
            assert context["relationship_memories"][0]["topic"] == "第一次旅行", role
            assert len(context["relationship_memories"]) <= 8
            assert "杭州" not in str(context.get("memories"))
        assert len(provider.calls) == 5


async def test_required_mode_rejects_missing_or_corrupt_weights_without_network(
    db_config, tmp_path
):
    for corrupt in (False, True):
        if corrupt:
            (tmp_path / "tokenizer.json").write_bytes(b"tampered")
            (tmp_path / "model_quantized.onnx").write_bytes(b"tampered")
        with pytest.raises(
            AppError, match="semantic_model_invalid" if corrupt else "semantic_model_missing"
        ):
            async with running(
                db_config, semantic_model_dir=tmp_path, semantic_retrieval="required"
            ):
                pytest.fail("must reject unusable local assets")


async def test_automatic_mode_keeps_lexical_retrieval_when_uninstalled(db_config, tmp_path):
    async with running(db_config, semantic_model_dir=tmp_path, semantic_retrieval="auto") as r:
        await seed(r, "第一次旅行", "我们第一次旅行去了杭州")
        await r.drain()
        await r.ingest(message("还记得第一次旅行吗？", event_id="q"))
        await r.drain()
        assert "杭州" in (await r.store.outbox(message().key))[-1]["text"]


async def test_fusion_filters_foreign_stale_and_retracted_candidates(runtime):
    from bae_pilot.config import ConversationRule

    key = message().key
    first = await seed(runtime, "饮品", "我喜欢喝拿铁", category="preference", subject="peer")
    second = await runtime.ingest(message("我只喝白水", event_id="water"))
    patch = RelationshipChange(
        category="preference",
        subject="peer",
        topic="饮品",
        content="我只喝白水",
        quote="我只喝白水",
        source_event_id=second.record_id,
        action="remember",
    )
    new = await runtime.store.edit_relationship_memory(key, patch, first, runtime.clock())
    hidden = await runtime.store.edit_relationship_memory(
        key, patch.model_copy(update={"action": "retract"}), new, runtime.clock()
    )
    other = ConversationRule(conversation_id="other")
    foreign = await runtime.store.ingest(
        message("想去海边", conversation_id=other.conversation_id),
        initial_mode="auto",
        authorized=True,
        now=runtime.clock(),
        debounce=0,
        max_wait=0,
        capacity=10,
    )
    wrong = await runtime.store.edit_relationship_memory(
        other,
        patch.model_copy(
            update={"source_event_id": foreign.record_id, "quote": "海边", "content": "海边"}
        ),
        None,
        runtime.clock(),
    )
    assert (
        await runtime.store.recall(
            key, "饮品", scores={first: 1.0, new: 1.0, hidden: 1.0, wrong: 1.0}
        )
        == []
    )


def test_setup_rejects_unverified_download_without_writing_files(tmp_path, monkeypatch, capsys):
    import io
    import urllib.request

    from bae_pilot.cli import main

    config = tmp_path / "settings.toml"
    config.write_text(f'semantic_model_dir = "{tmp_path}/models"')
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"not model data"))
    assert main(["--config", str(config), "setup-semantic"]) == 2
    assert "semantic_model_invalid" in capsys.readouterr().err
    assert not list((tmp_path / "models").glob("*"))


async def test_no_shared_words_and_uncertain_queries_with_local_model(db_config, local_bge):
    async with running(db_config, semantic_retrieval="required") as r:
        key = message().key
        examples = [
            ("称呼", "我不喜欢别人叫我小名", "你还记得可以喊我乳名吗？"),
            ("饮品", "我喜欢喝拿铁，不加糖", "你还记得我点咖啡要放糖吗？"),
            ("入睡习惯", "睡觉时不要有声音", None),
            ("花", "我最喜欢向日葵", None),
            ("口味", "吃火锅我只要清汤", None),
        ]
        for topic, text, _ in examples:
            await seed(r, topic, text, category="preference", subject="peer")
        for topic, _, query in examples[:2]:
            assert topic not in [m["topic"] for m in await r.store.recall(key, query)]
            best = (await r.recall(key, query))[0]
            assert best["semantic_match"] and best["topic"] == topic
        for query in ["还记得明天的天气吗", "你还记得我讨厌什么吗？"]:
            assert not any(m.get("semantic_match") for m in await r.recall(key, query))


async def test_paraphrased_plan_uses_the_cancellation_after_a_cached_match(db_config, local_bge):
    async with running(db_config, semantic_retrieval="required", context_message_limit=1) as r:
        key = message().key
        question = "还记得咱们那次登山计划吗？"
        for i, text in enumerate(["我们约好周六去爬山", "我们约好周末看电影"]):
            await r.ingest(message(text, event_id=f"plan-{i}"))
            await r.drain()
        plan = (await r.recall(key, question))[0]
        assert (plan["topic"], plan["status"]) == ("周六去爬山", "active")

        await r.ingest(message("周六去爬山的约定取消了", event_id="cancel"))
        await r.drain()
        assert [m["topic"] for m in await r.store.recall(key, question)] == ["周末看电影"]
        recalled = await r.recall(key, question)
        assert recalled[0]["previous_id"] == plan["memory_id"]
        assert recalled[0]["semantic_match"] and recalled[0]["status"] == "cancelled"
        assert plan["memory_id"] not in [m["memory_id"] for m in recalled]
        await r.ingest(message(question, event_id="ask-about-plan"))
        await r.drain()
        reply = (await r.store.outbox(key))[-1]["text"]
        assert "周六去爬山的约定取消了" in reply and "电影" not in reply


async def test_exact_topic_and_ambiguous_matches_do_not_gain_false_certainty(runtime):
    key = message().key
    a = await seed(runtime, "杭州", "我们去杭州游船")
    b = await seed(runtime, "苏州", "我们去苏州游船")
    selected = await runtime.store.recall(key, "杭州", scores={a: 0.82, b: 0.83})
    assert selected[0]["memory_id"] == a
    assert not any(row.get("semantic_match") for row in selected)


async def test_runtime_encoder_failure_falls_back_without_logging_content(db_config, caplog):
    from bae_pilot.services.retrieval import SemanticSearch

    class Unavailable:
        def encode(self, texts):
            raise ValueError("private-content-sentinel")

    async with running(db_config, semantic_retrieval="off") as r:
        await seed(r, "旅行", "西湖")
        r.semantic = SemanticSearch(Unavailable(), required=False)
        assert (await r.recall(message().key, "西湖"))[0]["topic"] == "旅行"
        assert "private-content-sentinel" not in caplog.text
        r.semantic = SemanticSearch(Unavailable(), required=True)
        with pytest.raises(AppError, match="semantic_inference_failed"):
            await r.recall(message().key, "西湖")


async def test_slow_search_cannot_block_ingestion_or_return_retracted_memory(db_config):
    import asyncio
    import threading

    from bae_pilot.services.retrieval import SemanticSearch

    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    class Match:
        def __matmul__(self, other):
            return 0.9

    class Slow:
        def encode(self, texts):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(4)
            return [Match() for _ in texts]

    async with running(db_config, semantic_retrieval="off") as r:
        key = message().key
        mid = await seed(r, "旅行", "西湖")
        r.semantic = SemanticSearch(Slow(), required=False)
        task = asyncio.create_task(r.recall(key, "出游"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            received = await asyncio.wait_for(
                r.ingest(message("那次说错了", event_id="correction")), 2
            )
            patch = RelationshipChange(
                category="experience",
                subject="shared",
                topic="旅行",
                content="撤回",
                quote="说错了",
                source_event_id=received.record_id,
                action="retract",
            )
            await r.store.edit_relationship_memory(key, patch, mid, r.clock())
        finally:
            release.set()
        assert await task == []


async def test_old_match_beyond_first_page_and_warm_cache(db_config):
    from bae_pilot.services.retrieval import SemanticSearch

    class Vector:
        def __init__(self, value):
            self.value = value

        def __matmul__(self, other):
            return float(self.value == other.value)

    class Encoder:
        def __init__(self):
            self.inputs = []

        def encode(self, texts):
            self.inputs.extend(texts)
            return [Vector("match" if "旅行" in s or "出游" in s else "other") for s in texts]

    async with running(db_config, semantic_retrieval="off") as r:
        key = message().key
        first = await seed(r, "旅行", "杭州")
        for i in range(66):
            await seed(r, f"读书{i}", f"第{i}本书")
        encoder = Encoder()
        r.semantic = SemanticSearch(encoder, required=False)
        for _ in range(2):
            assert (await r.recall(key, "出游"))[0]["memory_id"] == first
        assert encoder.inputs.count("旅行") == 1


async def test_standalone_snapshot_keeps_lexical_recall(runtime):
    mid = await seed(runtime, "旅行", "杭州")
    snap = await runtime.store.snapshot(message().key, runtime.clock(), 40, 32000)
    assert [r["memory_id"] for r in snap["relationship_memories"]] == [mid]


async def test_timeout_uses_keyword_results_while_local_encoder_is_still_busy(db_config):
    import asyncio
    import threading

    from bae_pilot.services.retrieval import SemanticSearch

    release = threading.Event()

    class Stalled:
        def encode(self, texts):
            release.wait(3)
            raise RuntimeError("private detail")

    async with running(db_config, semantic_retrieval="off") as r:
        mid = await seed(r, "电影", "星空")
        r.semantic = SemanticSearch(Stalled(), required=False, timeout=0.05)
        try:
            rows = await asyncio.wait_for(r.recall(message().key, "星空"), 1)
            assert [row["memory_id"] for row in rows] == [mid]
        finally:
            release.set()


async def test_parallel_queries_batch_misses_and_keep_scope_specific_cache():
    import asyncio

    from bae_pilot.services.retrieval import SemanticSearch

    class Vector:
        def __init__(self, text):
            self.text = text

        def __matmul__(self, other):
            return float(self.text == other.text)

    class Encoder:
        def __init__(self):
            self.calls = []

        def encode(self, texts):
            self.calls.append(list(texts))
            return [Vector(t) for t in texts]

    class Store:
        async def semantic_page(self, key, before, limit):
            return [
                {
                    "memory_id": 7,
                    "topic": key.conversation_id,
                    "content": "detail",
                    "quote": "detail",
                }
            ]

    encoder = Encoder()
    search = SemanticSearch(encoder, required=True)

    async def lookup(scope):
        return await search.scores(Store(), message(conversation_id=scope).key, "apple")

    assert await asyncio.gather(lookup("apple"), lookup("apple"), lookup("pear")) == [
        {7: 0.65},
        {7: 0.65},
        {},
    ]
    assert len(encoder.calls) == 1
    assert await lookup("apple") == {7: 0.65}
    assert await lookup("pear") == {}
    assert len(encoder.calls) == 1
    await search.close()
