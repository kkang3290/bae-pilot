"""Regression tests covering scheduler resilience, API bounds, connectors, memory and style."""

import asyncio
import json
import logging
import time

import httpx
import numpy as np
import pytest

from bae_pilot import profile, writing_style
from bae_pilot.agents.graph import ConversationGraph
from bae_pilot.agents.schemas import TalkResult
from bae_pilot.app import create_app
from bae_pilot.config import Settings
from bae_pilot.connectors.platform import MAX_RESPONSE_BYTES
from bae_pilot.domain import AppError
from bae_pilot.logging import StructuredFormatter
from bae_pilot.models.fake import FakeProvider
from bae_pilot.models.semantic import _base_url
from bae_pilot.services.memory import _page
from bae_pilot.services.retrieval import SemanticSearch
from bae_pilot.services.runtime import Runtime
from tests.helpers import RecordingProvider, message, running
from tests.test_platforms import (
    SECRET,
    TOKEN,
    VERIFY,
    Socket,
    configure,
    connected,
    encode,
    endpoint,
    signature,
)


def test_structured_formatter_serializes_extra_fields():
    formatter = StructuredFormatter()
    record = logging.LogRecord(
        "bae_pilot.test", logging.WARNING, __file__, 1, "job_failed", (), None
    )
    record.job_id = 42
    record.error_code = "model_timeout"
    parsed = json.loads(formatter.format(record))
    assert parsed["event"] == "job_failed"
    assert parsed["job_id"] == 42
    assert parsed["error_code"] == "model_timeout"
    assert parsed["level"] == "WARNING"


def test_writing_style_learn_counts_usable_samples_not_skipped_rows():
    skipped = [
        {"record_id": i, "text": f"看这个链接 https://example.com/{i}"} for i in range(1, 130)
    ]
    history = tuple(
        sample
        for text in [f"嗯嗯\n今天天气不错{i}呀" for i in range(10)]
        if (sample := writing_style.extract(text))
    )
    learned = writing_style.learn(skipped, history)
    assert learned["state"] == "ready"
    assert learned["sample_size"] == 10


def test_clipped_negation_and_case_insensitive_boundary_recall():
    assert profile.clipped_negation("我不希望你给我建议", "给我建议") is True
    assert profile.clipped_negation("以前不喜欢用表情，现在喜欢用表情", "喜欢用表情") is False
    boundary = {
        "memory_id": 1,
        "category": "preference",
        "subject": "peer",
        "topic": "沟通边界/ex",
        "dimension": "boundary",
        "quote": "不要主动提ex",
        "content": "不要主动提ex",
        "source_event_id": 1,
        "source_time": 1000.0,
    }
    _, retained = profile.for_turn(
        {"preferences": [boundary], "observations": []},
        ["还记得以前说过的EX吗？"],
        [boundary],
    )
    assert [m["memory_id"] for m in retained] == [1]


def test_memory_page_never_emits_empty_messages_when_continuing_with_no_new_ids():
    rows = [
        {
            "record_id": i,
            "received_at": 1000.0 + i,
            "payload": {
                "direction": "outbound",
                "origin": "bot",
                "message_type": "text",
                "text": "这是一条很长的机器人消息" * 20,
            },
        }
        for i in range(1, 8)
    ]
    end, context = _page(rows, [], 7, budget=600, continuing=True)
    assert end == 7
    assert context["new_message_ids"] == []
    assert len(context["messages"]) >= 1
    assert context["messages"][-1]["record_id"] == 7


async def test_channel_reply_length_limits_prevent_platform_rejection():
    provider = RecordingProvider(talk=[TalkResult(reply="测" * 700)])
    graph = ConversationGraph(provider, Settings())
    wecom = await graph.run(
        {
            "channel": "wecom",
            "messages": [
                {
                    "record_id": 1,
                    "direction": "inbound",
                    "origin": "peer",
                    "message_type": "text",
                    "text": "你好",
                }
            ],
            "style": "自然",
        }
    )
    assert wecom.status == "handoff" and wecom.reason == "invalid_reply_length"

    provider_ig = RecordingProvider(talk=[TalkResult(reply="a" * 1050)])
    graph_ig = ConversationGraph(provider_ig, Settings())
    ig = await graph_ig.run(
        {
            "channel": "instagram",
            "messages": [
                {
                    "record_id": 1,
                    "direction": "inbound",
                    "origin": "peer",
                    "message_type": "text",
                    "text": "你好",
                }
            ],
            "style": "自然",
        }
    )
    assert ig.status == "handoff" and ig.reason == "invalid_reply_length"


async def test_expanded_greetings_take_short_path():
    graph = ConversationGraph(FakeProvider(), Settings())
    for text in ("早上好", "晚上好", "hello", "Hi!"):
        result = await graph.run(
            {
                "messages": [
                    {
                        "record_id": 1,
                        "direction": "inbound",
                        "origin": "peer",
                        "message_type": "text",
                        "text": text,
                    }
                ],
                "style": "自然",
            }
        )
        assert result.trace == ["talk", "validate"]


def test_semantic_endpoint_override_requires_https(monkeypatch):
    monkeypatch.setenv("BAEPILOT_HF_ENDPOINT", "https://hf-mirror.com/")
    assert _base_url().startswith("https://hf-mirror.com/Xenova/bge-small-zh-v1.5/")
    monkeypatch.setenv("BAEPILOT_HF_ENDPOINT", "http://insecure.example.com")
    with pytest.raises(AppError, match="invalid_semantic_endpoint"):
        _base_url()


async def test_semantic_search_separates_query_cache_and_uses_numpy_and_partial_timeout():
    class NumpyEncoder:
        def __init__(self):
            self.calls = 0

        def encode(self, texts):
            self.calls += 1
            if self.calls == 2:
                time.sleep(0.15)
            out = []
            for text in texts:
                vec = (
                    np.array([1.0, 0.0], dtype=np.float32)
                    if "旅行" in text or "出游" in text
                    else np.array([0.0, 1.0], dtype=np.float32)
                )
                out.append(vec)
            return out

    class TwoPageStore:
        async def semantic_page(self, key, before, limit):
            if before is None:
                return [
                    {
                        "memory_id": 100 - i,
                        "topic": "旅行" if i == 0 else f"日常{i}",
                        "content": "杭州" if i == 0 else "普通",
                        "quote": "杭州" if i == 0 else "普通",
                    }
                    for i in range(64)
                ]
            return [{"memory_id": 1, "topic": "其他", "content": "其他", "quote": "其他"}]

    search = SemanticSearch(NumpyEncoder(), required=False, timeout=0.08)
    try:
        key = message().key
        scores = await search.scores(TwoPageStore(), key, "出游")
        # Page 1 matched memory_id 100; page 2 timed out, and page 1 results are preserved.
        assert 100 in scores and scores[100] >= 0.9
        # Query vectors live in _query_cache, not _cache.
        assert len(search._query_cache) == 1
        assert len(search._cache) >= 2
    finally:
        await search.close()


async def test_api_bigint_bounds_healthz_rate_limit_and_memory_sync(db_config):
    app = create_app(
        Settings(
            **db_config,
            api_token="test-management-token",
            debounce_s=0,
            min_send_interval_s=0,
        ),
        start_worker=False,
    )
    headers = {"Authorization": "Bearer test-management-token"}
    path = "/api/v1/channels/mock/accounts/demo-account/conversations/demo-chat"
    too_big = 2**63
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            assert (await http.get("/healthz")).status_code == 200
            status = (await http.get("/api/v1/status", headers=headers)).json()["data"]
            assert status["db_connected"] is True
            assert status["worker"] == "disabled"

            for method, url, body in [
                ("GET", f"/api/v1/events/{too_big}", None),
                ("GET", f"{path}/messages?before={too_big}", None),
                ("GET", f"{path}/outbox?before={too_big}", None),
                ("PATCH", path, {"mode": "paused", "expected_revision": too_big}),
                (
                    "PATCH",
                    "/api/v1/runtime-controls",
                    {"mode": "paused", "expected_revision": too_big},
                ),
            ]:
                resp = await http.request(method, url, json=body, headers=headers)
                assert resp.status_code == 422
                assert resp.json()["error"]["code"] == "validation_error"

            # Valid authenticated requests do not hit the 120/min failed-auth ceiling.
            for _ in range(125):
                assert (await http.get("/api/v1/status", headers=headers)).status_code == 200

            # Manual handoff + explicit memory-sync endpoint.
            runtime = app.state.runtime
            await runtime.ingest(
                message(
                    "我喜欢喝乌龙茶",
                    event_id="h1",
                    direction="outbound",
                    origin="human",
                    sender_id="self",
                )
            )
            sync = await http.post(f"{path}/memory-sync", headers=headers)
            assert sync.status_code == 200
            assert sync.json()["data"]["scheduled"] is True
            await runtime.drain()
            memories = await runtime.store.relationship_memories(message().key)
            assert any("乌龙茶" in m["quote"] for m in memories)

            # Closing DB flips /healthz to 503.
            await runtime.store.close()
            assert (await http.get("/healthz")).status_code == 503


async def test_scheduler_reap_and_loop_survive_unexpected_task_exception(db_config, caplog):
    r = Runtime(Settings(**db_config, debounce_s=0, min_send_interval_s=0))
    await r.start(worker=True)
    try:
        assert r.is_healthy()

        async def boom():
            raise RuntimeError("unexpected-worker-bug")

        r.scheduler._start("process", "synthetic-boom", boom())
        await asyncio.sleep(0.05)
        await r.tick()
        assert r.scheduler.worker_alive
        assert r.is_healthy()
        assert any(rec.getMessage() == "worker_task_failed" for rec in caplog.records)
    finally:
        await r.close()


async def test_discord_resets_gateway_on_invalid_session_and_hands_off_attachments(
    db_config, monkeypatch
):
    bot = configure(monkeypatch, "discord", "123", "456", TOKEN=TOKEN)
    urls = []
    async with connected(db_config, [bot]) as (_, r, _sent):
        connector = r.connector_for(bot[1])
        hello = {"op": 10, "d": {"heartbeat_interval": 45000}}
        sockets = iter(
            [
                Socket(
                    [
                        hello,
                        {
                            "op": 0,
                            "s": 1,
                            "t": "READY",
                            "d": {
                                "user": {"id": "123"},
                                "session_id": "sess-1",
                                "resume_gateway_url": "wss://gateway-us-east1-b.discord.gg",
                            },
                        },
                        {
                            "op": 0,
                            "s": 2,
                            "t": "MESSAGE_CREATE",
                            "d": {
                                "id": "m1",
                                "channel_id": "456",
                                "author": {"id": "789"},
                                "type": 0,
                                "content": "看这张图",
                                "attachments": [{"id": "att1"}],
                                "timestamp": "2026-10-10T10:25:45.000Z",
                            },
                        },
                        {"op": 9, "d": False},
                    ]
                ),
                Socket([hello, {"op": 7}]),
            ]
        )

        def fake_connect(url, **kwargs):
            urls.append(url)
            return next(sockets)

        monkeypatch.setattr("bae_pilot.connectors.streams.connect", fake_connect)
        await connector.read_events()
        assert (await r.store.conversation(bot[1]))["mode"] == "handoff"
        await connector.read_events()
        assert urls == [
            "wss://gateway.discord.gg/?v=10&encoding=json",
            "wss://gateway.discord.gg/?v=10&encoding=json",
        ]


async def test_platform_429_preserves_token_and_expired_token_retries_once(db_config, monkeypatch):
    binding = configure(
        monkeypatch,
        "feishu",
        "cli_test",
        "oc_peer",
        SECRET=SECRET,
        VERIFY_TOKEN=VERIFY,
        ENCRYPT_KEY="encrypt-secret",
    )
    replies = [
        {"code": 0, "tenant_access_token": "tok-1", "expire": 7200},
        httpx.Response(429, json={"code": 99991400}),
        # Next send reuses tok-1 (NOT wiped by 429), gets token expired code, refreshes tok-2 and succeeds!
        {"code": 99991663, "msg": "token expired"},
        {"code": 0, "tenant_access_token": "tok-2", "expire": 7200},
        {"code": 0, "data": {"message_id": "om_ok"}},
    ]
    async with connected(
        db_config, [binding], replies, channel_limits={"feishu": {"min_interval_s": 0}}
    ) as (_, r, sent):
        await r.ingest(
            message(
                "你好",
                channel="feishu",
                account_id="work",
                conversation_id="oc_peer",
                sender_id="ou_peer",
                event_id="e1",
            )
        )
        await r.drain()
        assert (await r.store.outbox(binding[1]))[0]["status"] == "failed"
        assert (await r.store.outbox(binding[1]))[0]["error"] == "platform_rate_limited"
        assert len(sent) == 2

        await r.ingest(
            message(
                "你好",
                channel="feishu",
                account_id="work",
                conversation_id="oc_peer",
                sender_id="ou_peer",
                event_id="e2",
            )
        )
        await r.drain()
        outbox = await r.store.outbox(binding[1])
        assert outbox[-1]["status"] == "sent"
        assert outbox[-1]["external_message_id"] == "om_ok"
        assert sent[2].headers["Authorization"] == "Bearer tok-1"
        assert sent[4].headers["Authorization"] == "Bearer tok-2"


async def test_oversized_outbound_response_is_bounded_and_slack_files_hand_off(
    db_config, monkeypatch
):
    binding = configure(
        monkeypatch, "slack", "Ubot", "Droom", TOKEN=TOKEN, SECRET=SECRET, TEAM_ID="T1"
    )
    huge = httpx.Response(200, content=b"{" + b" " * (MAX_RESPONSE_BYTES + 16) + b"}")
    async with connected(db_config, [binding], [huge]) as (http, r, _sent):
        stamp = str(int(time.time()))

        async def post(event):
            body = encode(event)
            signed = signature(SECRET, f"v0:{stamp}:".encode() + body)
            return await http.post(
                endpoint("slack"),
                content=body,
                headers={
                    "X-Slack-Request-Timestamp": stamp,
                    "X-Slack-Signature": "v0=" + signed.hex(),
                },
            )

        # Pure text triggers send -> huge response bounded -> unknown
        await post(
            {
                "type": "event_callback",
                "team_id": "T1",
                "event_id": "Ev-huge",
                "event": {
                    "type": "message",
                    "channel_type": "im",
                    "user": "U1",
                    "channel": "Droom",
                    "text": "你好",
                    "ts": "1777777777.02",
                },
            }
        )
        await r.drain()
        assert (await r.store.outbox(binding[1]))[0]["status"] == "unknown"

        # Text + file attachment triggers handoff
        await post(
            {
                "type": "event_callback",
                "team_id": "T1",
                "event_id": "Ev-file",
                "event": {
                    "type": "message",
                    "channel_type": "im",
                    "user": "U1",
                    "channel": "Droom",
                    "text": "看附件",
                    "files": [{"id": "F1"}],
                    "ts": "1777777778.02",
                },
            }
        )
        assert (await r.store.conversation(binding[1]))["mode"] == "handoff"


async def test_configurable_timezone_controls_timeline_day(db_config):
    # 2026-02-05T18:00:00Z is 2026-02-06 in Asia/Shanghai, 2026-02-05 in UTC.
    async with running(db_config, timezone="UTC") as r:
        await r.ingest(
            message("我喜欢喝拿铁", event_id="tz-1", occurred_at="2026-02-05T18:00:00+00:00")
        )
        await r.drain()
        timeline = await r.store.relationship_timeline(message().key)
        assert timeline[0]["timeline_day"] == "2026-02-05"
