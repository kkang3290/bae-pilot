"""Synthetic platform callbacks go through ASGI, a real Store and the actual dispatcher."""

import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bae_pilot.app import create_app
from bae_pilot.config import Account, ConversationRule, Settings
from bae_pilot.connectors.mock import MockConnector
from bae_pilot.connectors.platform import Platform
from bae_pilot.connectors.registry import PLATFORMS
from bae_pilot.domain import AppError
from bae_pilot.services.runtime import Runtime
from tests.helpers import message, start_sends

TOKEN = "123456:synthetic-bot-token"
SECRET = "synthetic-signing-secret"
VERIFY = "synthetic-verify-token"
MANAGEMENT = "synthetic-management-secret"
AUTH = {"Authorization": f"Bearer {MANAGEMENT}"}
PREFIX = "BAEPILOT_TEST_BOT"


def configure(monkeypatch, channel, self_id, conversation, **secrets):
    for name, value in secrets.items():
        monkeypatch.setenv(f"{PREFIX}_{name}", value)
    return (
        Account(channel=channel, account_id="work", self_id=self_id, env_prefix=PREFIX),
        ConversationRule(channel=channel, account_id="work", conversation_id=conversation),
    )


@asynccontextmanager
async def connected(db_config, bindings, replies=(), **options):
    sent = []
    responses = iter(replies)

    def respond(request):
        sent.append(request)
        reply = next(responses)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    accounts, rules = zip(*bindings, strict=True)
    settings = Settings(
        **db_config,
        accounts=accounts,
        conversations=rules,
        api_token=MANAGEMENT,
        semantic_retrieval="off",
        debounce_s=0,
        min_send_interval_s=0,
        **options,
    )
    app = create_app(settings, start_worker=False, connector_transport=httpx.MockTransport(respond))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield http, app.state.runtime, sent


def endpoint(channel):
    return f"/webhooks/v1/{channel}/work"


def telegram():
    return {
        "update_id": 58,
        "message": {
            "message_id": 11,
            "date": 1777777777,
            "chat": {"type": "private", "id": 257},
            "from": {"id": 257, "is_bot": False},
            "text": "你好",
        },
    }


@pytest.fixture
def example_settings(db_config, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    template = (root / "examples/connectors.toml").read_text()
    default = Settings.model_validate(tomllib.loads(template))
    assert [account.channel for account in default.accounts] == ["telegram"]
    # Uncomment each optional account and conversation block, leaving prose alone.
    enabled = re.sub(r"(?m)^# (?=\[\[|[a-z_]+ = )", "", template)
    settings = Settings(**db_config, **tomllib.loads(enabled), semantic_retrieval="off")
    assert {rule.channel for rule in settings.conversations} == PLATFORMS.keys()
    assert all(rule.mode == "paused" for rule in settings.conversations)
    env_example = (root / ".env.example").read_text()
    values = {
        "TOKEN": TOKEN,
        "AGENT_ID": "1000002",
        "AES_KEY": base64.b64encode(bytes(range(32))).decode().rstrip("="),
    }
    for account in settings.accounts:
        for suffix in PLATFORMS[account.channel].required:
            variable = f"{account.env_prefix}_{suffix}"
            assert f"# {variable}=" in env_example
            monkeypatch.setenv(variable, values.get(suffix, SECRET))
    return settings


async def test_example_covers_every_platform_and_only_starts_outbound_listeners(
    example_settings, monkeypatch
):
    listening = set()
    ready = asyncio.Event()

    async def listen(self):
        listening.add(self.account.channel)
        if len(listening) == 3:
            ready.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(Platform, "listen", listen)
    runtime = Runtime(example_settings)
    await runtime.start()
    try:
        await asyncio.wait_for(ready.wait(), 2)
        assert listening == {"wechat", "dingtalk", "discord"}
        assert all(c["available"] for c in runtime.platforms.report())
        tasks = list(runtime.platforms.tasks)
        assert len(tasks) == 3
    finally:
        await runtime.close()
    assert all(task.cancelled() for task in tasks)


async def test_unsupported_private_message_hands_off_without_storing_attachments(
    db_config, monkeypatch
):
    binding = configure(monkeypatch, "telegram", "123456", "257", TOKEN=TOKEN, SECRET=SECRET)
    async with connected(db_config, [binding]) as (http, r, sent):
        event = telegram()
        event["message"].pop("text")
        event["message"]["photo"] = [{"file_id": "attachment-do-not-download"}]
        response = await http.post(
            endpoint("telegram"), json=event, headers={"X-Telegram-Bot-Api-Secret-Token": SECRET}
        )
        assert response.status_code == 200
        await r.drain()
        assert not sent
        assert (await r.store.conversation(binding[1]))["mode"] == "handoff"
        (row,) = await r.store.messages(binding[1])
        assert "attachment-do-not-download" not in str(await r.store.event(row["record_id"]))


async def test_telegram_binds_account_filters_retries_and_sends_once(
    db_config, monkeypatch, caplog
):
    bot, rule = configure(monkeypatch, "telegram", "123456", "257", TOKEN=TOKEN, SECRET=SECRET)
    async with connected(
        db_config, [(bot, rule)], [{"ok": True, "result": {"message_id": 88}}]
    ) as (http, r, sent):
        path = endpoint("telegram")
        headers = {"X-Telegram-Bot-Api-Secret-Token": SECRET}
        assert (await http.post(path, json=telegram(), headers=AUTH)).status_code == 401
        assert (
            await http.post(path.replace("work", "other"), json=telegram(), headers=headers)
        ).status_code == 404
        for updates in (
            {"chat": {"type": "group", "id": 257}},
            {"from": {"id": 257, "is_bot": True}},
            {"chat": {"type": "private", "id": 999}, "from": {"id": 999, "is_bot": False}},
        ):
            event = telegram()
            event["message"].update(updates)
            assert (await http.post(path, json=event, headers=headers)).status_code == 200
        assert (await r.store.status())["conversations"] == []
        for _ in range(2):
            assert (await http.post(path, json=telegram(), headers=headers)).status_code == 200
        await r.drain()
        assert (
            len(sent) == 1
            and str(sent[0].url) == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
        )
        assert json.loads(sent[0].content) == {"chat_id": "257", "text": "我在，想聊什么？"}
        (row,) = await r.store.outbox(rule)
        assert (row["status"], row["external_message_id"]) == ("sent", "88")
        assert len(await r.store.messages(rule)) == 2
        report = await http.get("/api/v1/connectors", headers=AUTH)
        active = next(c for c in report.json()["data"] if c["channel"] == "telegram")
        assert active["account_id"] == "work" and active["receives_events"] and active["send_text"]
        assert not active["query_delivery"]
        for value in (TOKEN, SECRET):
            assert value not in caplog.text + report.text + repr(r.settings)
        assert (
            await http.post(
                "/api/v1/mock/events",
                headers=AUTH,
                json={
                    **rule.model_dump(include={"account_id", "conversation_id", "channel"}),
                    "sender_id": "257",
                    "event_id": "injected",
                    "text": "hello",
                },
            )
        ).status_code == 422


@pytest.mark.parametrize(
    "response,expected",
    [
        (httpx.ReadTimeout("private"), "unknown"),
        (httpx.Response(503), "unknown"),
        (httpx.Response(408), "unknown"),
        (httpx.Response(409), "unknown"),
        (httpx.Response(403), "failed"),
        (httpx.Response(200, text="bad"), "unknown"),
        ({"ok": True, "result": {"message_id": {"malformed": 1}}}, "unknown"),
        ({"ok": False, "error_code": 403}, "failed"),
    ],
)
async def test_unconfirmed_delivery_is_never_retried(db_config, monkeypatch, response, expected):
    binding = configure(monkeypatch, "telegram", "123456", "257", TOKEN=TOKEN, SECRET=SECRET)
    async with connected(db_config, [binding], [response]) as (http, r, sent):
        await http.post(
            endpoint("telegram"),
            json=telegram(),
            headers={"X-Telegram-Bot-Api-Secret-Token": SECRET},
        )
        await r.drain()
        (row,) = await r.store.outbox(binding[1])
        assert row["status"] == expected and len(sent) == 1
        if expected == "unknown":
            with pytest.raises(AppError, match="delivery_query_unavailable"):
                await r.reconcile(row["send_id"])
            await r.reconcile(row["send_id"], "failed")
        await r.drain()
        assert len(sent) == 1


async def test_credentials_are_required_at_startup(db_config, monkeypatch):
    monkeypatch.delenv(f"{PREFIX}_SECRET", raising=False)
    bot, rule = configure(monkeypatch, "telegram", "123456", "257", TOKEN=TOKEN)
    runtime = Runtime(Settings(**db_config, accounts=[bot], conversations=[rule]))
    with pytest.raises(AppError, match="connector_credentials_missing"):
        await runtime.start(worker=False)
    assert runtime.store is None
    assert TOKEN not in repr(runtime.settings)


async def test_telegram_separates_accounts_even_for_identical_peer_and_event_ids(
    db_config, monkeypatch
):
    bot, rule = configure(monkeypatch, "telegram", "123456", "257", TOKEN=TOKEN, SECRET=SECRET)
    other = Account(channel="telegram", account_id="other", self_id="99", env_prefix="SECOND_BOT")
    second = rule.model_copy(update={"account_id": "other", "mode": "paused"})
    accounts = [(bot, rule), (other, second)]
    monkeypatch.setenv("SECOND_BOT_TOKEN", "99:another-token")
    monkeypatch.setenv("SECOND_BOT_SECRET", SECRET)
    with pytest.raises(AppError, match="duplicate_telegram_secret"):
        async with connected(db_config, accounts):
            pytest.fail("a shared webhook secret would let either account impersonate the other")
    monkeypatch.setenv("SECOND_BOT_SECRET", "different-secret")
    replies = [{"ok": True, "result": {"message_id": 88}}]
    async with connected(db_config, accounts, replies) as (http, r, sent):
        path = endpoint("telegram")
        other_path = path.replace("work", "other")
        header = "X-Telegram-Bot-Api-Secret-Token"
        assert (
            await http.post(other_path, json=telegram(), headers={header: SECRET})
        ).status_code == 401
        for route, secret in ((path, SECRET), (other_path, "different-secret")):
            response = await http.post(route, json=telegram(), headers={header: secret})
            assert response.status_code == 200
        await r.drain()
        assert len(sent) == 1 and TOKEN in sent[0].url.path
        assert len(await r.store.messages(rule)) == 2
        assert len(await r.store.messages(second)) == 1
        assert await r.store.outbox(second) == []


async def test_reassigning_an_external_account_cannot_inherit_old_conversations(
    db_config, monkeypatch
):
    binding = configure(monkeypatch, "telegram", "123456", "257", TOKEN=TOKEN, SECRET=SECRET)
    async with connected(db_config, [binding]) as (http, _, _sent):
        await http.post(
            endpoint("telegram"),
            json=telegram(),
            headers={"X-Telegram-Bot-Api-Secret-Token": SECRET},
        )
    replacement = configure(
        monkeypatch, "telegram", "99", "257", TOKEN="99:replacement", SECRET=SECRET
    )
    with pytest.raises(AppError, match="connector_identity_changed"):
        async with connected(db_config, [replacement]):
            pytest.fail("a different bot could process pending jobs")
    original = configure(
        monkeypatch, "telegram", "123456", "257", TOKEN="123456:rotated", SECRET=SECRET
    )
    async with connected(db_config, [original], [{"ok": True, "result": {"message_id": 22}}]) as (
        _,
        r,
        sent,
    ):
        await r.drain()
        assert len(sent) == 1 and "123456:rotated" in sent[0].url.path


def signature(secret, body):
    return hmac.digest(secret.encode(), body, "sha256")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


async def test_slack_signs_raw_bytes_and_requires_correct_team(db_config, monkeypatch):
    binding = configure(
        monkeypatch, "slack", "Ubot", "Droom", TOKEN=TOKEN, SECRET=SECRET, TEAM_ID="T1"
    )
    async with connected(db_config, [binding], [{"ok": True, "ts": "171.0002"}]) as (http, r, sent):

        async def post(event, stamp=None):
            stamp = stamp or str(int(time.time()))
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

        assert (await post({"type": "url_verification", "challenge": "test"})).json() == {
            "challenge": "test"
        }
        payload = {
            "type": "event_callback",
            "team_id": "T1",
            "event_id": "Ev1",
            "event": {
                "type": "message",
                "channel_type": "im",
                "user": "U1",
                "channel": "Droom",
                "text": "你好",
                "ts": "1777777777.02",
            },
        }
        assert (await post(payload, "1")).status_code == 401
        assert (await post({**payload, "team_id": "other"})).status_code == 403
        assert (await post(payload)).status_code == 200
        await r.drain()
        assert sent[0].url.path == "/api/chat.postMessage"
        assert json.loads(sent[0].content)["channel"] == "Droom"
        assert sent[0].headers["Authorization"] == f"Bearer {TOKEN}"
        assert (await r.store.outbox(binding[1]))[0]["external_message_id"] == "171.0002"


async def test_line_batch_and_target_binding(db_config, monkeypatch):
    binding = configure(monkeypatch, "line", "Ubot", "Upeer", TOKEN=TOKEN, SECRET=SECRET)
    async with connected(db_config, [binding], [{"sentMessages": [{"id": "44"}]}]) as (
        http,
        r,
        sent,
    ):
        payload = {
            "destination": "Ubot",
            "events": [
                {
                    "type": "message",
                    "source": {"type": "user", "userId": "Upeer"},
                    "timestamp": 1777777777000,
                    "message": {"id": str(i), "type": "text", "text": "你好"},
                }
                for i in range(2)
            ],
        }
        body = encode(payload)
        headers = {"x-line-signature": base64.b64encode(signature(SECRET, body)).decode()}
        assert (
            await http.post(endpoint("line"), content=body + b" ", headers=headers)
        ).status_code == 401
        assert (await http.post(endpoint("line"), content=body, headers=headers)).status_code == 200
        await r.drain()
        assert len(await r.store.messages(binding[1])) == 3
        assert sent[0].url.path == "/v2/bot/message/push"
        assert json.loads(sent[0].content)["to"] == "Upeer"
        assert (await r.store.outbox(binding[1]))[0]["status"] == "sent"


@pytest.mark.parametrize("channel", ["whatsapp", "messenger", "instagram"])
async def test_meta_verification_batch_and_send(db_config, monkeypatch, channel):
    binding = configure(
        monkeypatch, channel, "123", "456", TOKEN=TOKEN, SECRET=SECRET, VERIFY_TOKEN=VERIFY
    )
    reply = (
        {"messages": [{"id": "wamid.sent"}]}
        if channel == "whatsapp"
        else {"message_id": "mid.sent"}
    )
    async with connected(db_config, [binding], [reply]) as (http, r, sent):
        path = endpoint(channel)
        params = {"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "1122"}
        assert (await http.get(path, params=params)).text == "1122"
        assert (
            await http.get(path, params={**params, "hub.verify_token": "bad"})
        ).status_code == 401
        if channel == "whatsapp":
            data = {
                "object": "whatsapp_business_account",
                "entry": [
                    {
                        "changes": [
                            {
                                "field": "messages",
                                "value": {
                                    "metadata": {"phone_number_id": "123"},
                                    "messages": [
                                        {
                                            "from": "456",
                                            "id": "wamid.A/+=",
                                            "type": "text",
                                            "timestamp": "1777777777",
                                            "text": {"body": "你好"},
                                        }
                                    ],
                                },
                            }
                        ]
                    }
                ],
            }
        else:
            event = {
                "sender": {"id": "456"},
                "recipient": {"id": "123"},
                "timestamp": 1777777777000,
                "message": {"mid": "m.A/+=", "text": "你好"},
            }
            data = {
                "object": "page" if channel == "messenger" else "instagram",
                "entry": [
                    {
                        "id": "123",
                        "messaging": [
                            event,
                            {**event, "message": {"mid": "echo", "text": "echo", "is_echo": True}},
                        ],
                    }
                ],
            }
        body = encode(data)
        headers = {"X-Hub-Signature-256": "sha256=" + signature(SECRET, body).hex()}
        assert (await http.post(path, content=body + b" ", headers=headers)).status_code == 401
        assert (await http.post(path, content=body, headers=headers)).status_code == 200
        await r.drain()
        (row,) = await r.store.outbox(binding[1])
        assert row["status"] == "sent" and len(sent) == 1
        assert sent[0].url.path.endswith("/123/messages")
        out = json.loads(sent[0].content)
        if channel == "whatsapp":
            assert out["to"] == "456" and out["messaging_product"] == "whatsapp"
        else:
            assert out["recipient"] == {"id": "456"}


async def test_qq_callback_challenge_signature_and_reference_survive_restart(
    db_config, monkeypatch
):
    binding = configure(monkeypatch, "qq", "123", "OPEN_ID", SECRET=SECRET)
    private = Ed25519PrivateKey.from_private_bytes((SECRET.encode() * 2)[:32])
    now = str(int(time.time()))
    payload = {
        "op": 0,
        "t": "C2C_MESSAGE_CREATE",
        "d": {
            "id": "opaque-id/++",
            "author": {"user_openid": "OPEN_ID"},
            "timestamp": "2026-01-01T01:02:03+08:00",
            "content": "你好",
        },
    }
    body = encode(payload)
    signed = private.sign(now.encode() + body).hex()
    headers = {"X-Bot-Appid": "123", "X-Signature-Ed25519": signed, "X-Signature-Timestamp": now}
    async with connected(db_config, [binding]) as (http, r, sent):
        path = endpoint("qq")
        token = "abcdefghijklmnop"
        challenge = encode({"op": 13, "d": {"plain_token": token, "event_ts": now}})
        assert (
            await http.post(path, headers={"X-Bot-Appid": "123"}, content=challenge)
        ).status_code == 401

        async def post_signed(raw):
            signature = private.sign(now.encode() + raw).hex()
            return await http.post(
                path,
                headers={"X-Signature-Timestamp": now, "X-Signature-Ed25519": signature},
                content=raw,
            )

        result = await post_signed(challenge)
        private.public_key().verify(
            bytes.fromhex(result.json()["signature"]), (now + token).encode()
        )
        assert (await post_signed(encode({"op": 1, "d": 1234}))).json() == {"op": 11, "d": 1234}
        assert (
            await http.post(path, content=body, headers={**headers, "X-Bot-Appid": "999"})
        ).status_code == 403
        assert (await http.post(path, content=body + b" ", headers=headers)).status_code == 401
        assert (await http.post(path, content=body, headers=headers)).json() == {"op": 12, "d": 0}
    async with connected(
        db_config, [binding], [{"access_token": "ok", "expires_in": "7200"}, {"id": "sent"}]
    ) as (_, r, sent):
        await r.drain()
        assert sent[0].url.path == "/app/getAppAccessToken"
        assert sent[1].url.path == "/v2/users/OPEN_ID/messages"
        assert json.loads(sent[1].content)["msg_id"] == "opaque-id/++"
        assert (await r.store.outbox(binding[1]))[0]["status"] == "sent"


async def test_wechat_long_poll_context_is_private_and_cursor_advances_after_ingest(
    db_config, monkeypatch
):
    binding = configure(monkeypatch, "wechat", "id@im.bot", "peer@im.wechat", TOKEN=TOKEN)
    event = {
        "message_id": 872,
        "from_user_id": "peer@im.wechat",
        "to_user_id": "id@im.bot",
        "message_type": 1,
        "message_state": 2,
        "context_token": "private-context",
        "item_list": [{"type": 1, "text_item": {"text": "你好"}}],
        "create_time_ms": 1777777777000,
    }
    page = {
        "ret": 0,
        "msgs": [
            {**event, "group_id": "group"},
            {**event, "message_type": 2},
            {**event, "from_user_id": "unlisted/opaque+peer="},
            event,
        ],
        "get_updates_buf": "next-page",
    }
    async with connected(db_config, [binding], [page]) as (http, r, sent):
        connector = r.connector_for(binding[1])
        await connector.read_events()
        assert sent[0].url.path == "/ilink/bot/getupdates"
        assert sent[0].headers["Authorization"] == f"Bearer {TOKEN}"
        (incoming,) = await r.store.messages(binding[1])
        result = await http.get(f"/api/v1/events/{incoming['record_id']}", headers=AUTH)
        assert "private-context" not in result.text
    async with connected(db_config, [binding], [page, {"ret": 0}]) as (_, r, sent):
        await r.connector_for(binding[1]).read_events()
        assert json.loads(sent[0].content)["get_updates_buf"] == "next-page"
        await r.drain()
        (row,) = await r.store.outbox(binding[1])
        assert row["status"] == "sent" and len(sent) == 2
        msg = json.loads(sent[1].content)["msg"]
        assert msg["context_token"] == "private-context"
        assert msg["client_id"] == row["send_id"] and msg["to_user_id"] == "peer@im.wechat"
        assert msg["item_list"][0]["text_item"]["text"] == row["text"]


def encrypt(key, iv, plain, block=128):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    padding = PKCS7(block).padder()
    padded = padding.update(plain) + padding.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


@pytest.mark.parametrize("channel", ["feishu", "lark"])
async def test_lark_encrypted_handshake_and_message(db_config, monkeypatch, channel):
    binding = configure(
        monkeypatch,
        channel,
        "cli_test",
        "oc_peer",
        SECRET=SECRET,
        VERIFY_TOKEN=VERIFY,
        ENCRYPT_KEY="encrypt-secret",
    )
    replies = [
        {"code": 0, "tenant_access_token": "access", "expire": 7200},
        {"code": 0, "data": {"message_id": "sent"}},
    ]
    async with connected(db_config, [binding], replies) as (http, r, sent):

        async def post(data, tamper=False):
            iv = b"1" * 16
            key = hashlib.sha256(b"encrypt-secret").digest()
            cipher = encrypt(key, iv, encode(data))
            body = encode({"encrypt": base64.b64encode(iv + cipher).decode()})
            stamp = str(int(time.time()))
            token = hashlib.sha256((stamp + "nonce" + "encrypt-secret").encode() + body).hexdigest()
            return await http.post(
                endpoint(channel),
                content=body,
                headers={
                    "X-Lark-Signature": "bad" if tamper else token,
                    "X-Lark-Request-Timestamp": stamp,
                    "X-Lark-Request-Nonce": "nonce",
                },
            )

        challenge = {"type": "url_verification", "token": VERIFY, "challenge": "123"}
        assert (await post(challenge, True)).status_code == 401
        assert (await post(challenge)).json() == {"challenge": "123"}
        msg = {
            "header": {
                "app_id": "cli_test",
                "token": VERIFY,
                "event_type": "im.message.receive_v1",
            },
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_peer"}},
                "message": {
                    "message_id": "om_first",
                    "message_type": "text",
                    "content": '{"text":"你好"}',
                    "chat_type": "p2p",
                    "chat_id": "oc_peer",
                    "create_time": "1777777777000",
                },
            },
        }
        assert (await post(msg, True)).status_code == 401
        assert (await post(msg)).status_code == 200
        await r.drain()
        assert sent[1].url.host == (
            "open.feishu.cn" if channel == "feishu" else "open.larksuite.com"
        )
        assert sent[1].url.params["receive_id_type"] == "chat_id"
        assert json.loads(sent[1].content)["receive_id"] == "oc_peer"
        assert (await r.store.outbox(binding[1]))[0]["status"] == "sent"


async def test_wecom_encrypted_url_verification_and_app_reply(db_config, monkeypatch):
    key = bytes(range(32))
    binding = configure(
        monkeypatch,
        "wecom",
        "ww123",
        "staff",
        SECRET=SECRET,
        VERIFY_TOKEN=VERIFY,
        AES_KEY=base64.b64encode(key).decode().rstrip("="),
        AGENT_ID="1000002",
    )
    path = endpoint("wecom")
    replies = [
        {"errcode": 0, "access_token": "access", "expires_in": 7200},
        {"errcode": 0, "msgid": "m1"},
    ]
    async with connected(db_config, [binding], replies) as (http, r, sent):

        def encrypted(msg):
            raw = b"n" * 16 + len(msg).to_bytes(4, "big") + msg + b"ww123"
            cipher = base64.b64encode(encrypt(key, key[:16], raw, 256)).decode()
            stamp = str(int(time.time()))
            signed = "".join(sorted([stamp, "n", VERIFY, cipher])).encode()
            return cipher, {
                "timestamp": stamp,
                "nonce": "n",
                "msg_signature": hashlib.sha1(signed).hexdigest(),
            }

        cipher, params = encrypted(b"123")
        assert (await http.get(path, params={**params, "echostr": cipher})).text == "123"
        msg = """<xml><ToUserName>ww123</ToUserName><FromUserName>staff</FromUserName>
        <CreateTime>1777777777</CreateTime><MsgType>text</MsgType><Content>你好</Content>
        <MsgId>456</MsgId><AgentID>1000002</AgentID></xml>""".encode()
        cipher, params = encrypted(msg)
        body = f"<xml><Encrypt><![CDATA[{cipher}]]></Encrypt></xml>".encode()
        assert (
            await http.post(path, params={**params, "nonce": "z"}, content=body)
        ).status_code == 401
        assert (await http.post(path, params=params, content=body)).text == "success"
        await r.drain()
        assert sent[1].url.path == "/cgi-bin/message/send"
        assert json.loads(sent[1].content)["touser"] == "staff"
        assert (await r.store.outbox(binding[1]))[0]["status"] == "sent"


class Socket:
    """Replace only the external WebSocket endpoint."""

    def __init__(self, frames):
        self.frames = iter(frames)
        self.written = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def send(self, data):
        self.written.append(json.loads(data))

    async def recv(self):
        return json.dumps(next(self.frames))

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return json.dumps(next(self.frames))
        except StopIteration:
            raise StopAsyncIteration from None


async def test_discord_gateway_direct_only_resume_and_disable_mentions(db_config, monkeypatch):
    bot = configure(monkeypatch, "discord", "123", "456", TOKEN=TOKEN)
    async with connected(db_config, [bot], [{"id": "sent"}]) as (_, r, sent):
        connector = r.connector_for(bot[1])
        hello = {"op": 10, "d": {"heartbeat_interval": 45000}}
        msg = {
            "id": "99",
            "channel_id": "456",
            "author": {"id": "789"},
            "type": 0,
            "content": "你好",
            "timestamp": "2026-10-10T10:25:45.000Z",
        }
        socket = Socket(
            [
                hello,
                {
                    "op": 0,
                    "s": 1,
                    "t": "READY",
                    "d": {
                        "user": {"id": "123"},
                        "session_id": "key",
                        "resume_gateway_url": "wss://gateway-us-east1-b.discord.gg",
                    },
                },
                {"op": 0, "s": 2, "t": "MESSAGE_CREATE", "d": {**msg, "guild_id": "group"}},
                {
                    "op": 0,
                    "s": 3,
                    "t": "MESSAGE_CREATE",
                    "d": {**msg, "author": {"id": "10", "bot": True}},
                },
                {"op": 0, "s": 4, "t": "MESSAGE_CREATE", "d": msg},
                {"op": 1},
                {"op": 7},
            ]
        )
        monkeypatch.setattr("bae_pilot.connectors.streams.connect", lambda url, **kwargs: socket)
        await connector.read_events()
        assert socket.written[0]["op"] == 2 and socket.written[0]["d"]["intents"] == 4096
        assert {"op": 1, "d": 4} in socket.written
        await r.drain()
        assert len(sent) == 1 and sent[0].url.path == "/api/v10/channels/456/messages"
        assert json.loads(sent[0].content)["allowed_mentions"] == {"parse": []}
        assert (await r.store.outbox(bot[1]))[0]["status"] == "sent"
        socket = Socket([hello, {"op": 9, "d": False}])
        await connector.read_events()
        assert socket.written[0]["op"] == 6 and socket.written[0]["d"]["seq"] == 4


async def test_dingtalk_stream_ack_and_send_to_staff_only(db_config, monkeypatch):
    bot = configure(monkeypatch, "dingtalk", "dingApp", "staff", SECRET=SECRET)
    replies = [
        {"endpoint": "wss://wss-open-connection.dingtalk.com/connect", "ticket": "private"},
        {"accessToken": "ok", "expireIn": 7200},
        {"processQueryKey": "sent"},
    ]
    async with connected(db_config, [bot], replies) as (_, r, sent):
        data = {
            "conversationType": "1",
            "robotCode": "dingApp",
            "senderStaffId": "staff",
            "msgtype": "text",
            "msgId": "abc+/=",
            "text": {"content": "你好"},
            "createAt": 1777777777000,
        }
        headers = {"topic": "/v1.0/im/bot/messages/get", "messageId": "ack"}
        socket = Socket(
            [
                {"type": "SYSTEM", "headers": {"topic": "ping", "messageId": "p"}, "data": "{}"},
                {"type": "CALLBACK", "headers": headers, "data": json.dumps(data)},
                {"type": "CALLBACK", "headers": headers, "data": json.dumps(data)},
                {
                    "type": "SYSTEM",
                    "headers": {"topic": "disconnect", "messageId": "d"},
                    "data": "{}",
                },
            ]
        )
        monkeypatch.setattr("bae_pilot.connectors.streams.connect", lambda url, **kwargs: socket)
        await r.connector_for(bot[1]).read_events()
        assert socket.written[0]["headers"]["messageId"] == "p"
        assert (
            socket.written[1]["code"] == 200 and socket.written[1]["headers"]["messageId"] == "ack"
        )
        await r.drain()
        assert [req.url.path for req in sent] == [
            "/v1.0/gateway/connections/open",
            "/v1.0/oauth2/accessToken",
            "/v1.0/robot/oToMessages/batchSend",
        ]
        assert json.loads(sent[-1].content)["userIds"] == ["staff"]
        assert (await r.store.outbox(bot[1]))[0]["status"] == "sent"


async def test_slow_channel_at_capacity_does_not_block_telegram(db_config, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    class Waiting(MockConnector):
        async def send(self, intent):
            entered.set()
            await release.wait()
            return await super().send(intent)

    bot, rule = configure(monkeypatch, "telegram", "123456", "257", TOKEN=TOKEN, SECRET=SECRET)
    bindings = [
        (bot, rule),
        (Account(), ConversationRule()),
        (Account(account_id="other"), ConversationRule(account_id="other")),
    ]
    async with connected(
        db_config,
        bindings,
        [{"ok": True, "result": {"message_id": 88}}],
        max_parallel_sends=2,
        channel_limits={"mock": {"max_parallel": 1, "min_interval_s": 0}},
    ) as (http, r, sent):
        r.connectors["mock"] = Waiting(r.store)
        await r.ingest(message())
        await r.ingest(message(account_id="other"))
        assert await start_sends(r) == 1
        try:
            await asyncio.wait_for(entered.wait(), 2)
            blocked = set(r.scheduler.tasks)
            response = await http.post(
                endpoint("telegram"),
                json=telegram(),
                headers={"X-Telegram-Bot-Api-Secret-Token": SECRET},
            )
            assert response.status_code == 200
            for _ in range(2):
                assert await r.tick() == 1
                await asyncio.gather(*(set(r.scheduler.tasks) - blocked))
            assert (await r.store.outbox(rule))[0]["status"] == "sent" and len(sent) == 1
            assert (await r.store._one("SELECT count(*) AS n FROM outbox WHERE status='pending'"))[
                "n"
            ] == 1
        finally:
            release.set()
            await r.drain()
