"""Outbound-only WebSocket connections for Discord Gateway and DingTalk Stream."""

import asyncio
import json
import logging
import random
import sys
from urllib.parse import urlencode, urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from bae_pilot.connectors.platform import Platform, Rejected, check_target

# Websocket debug frames and ticket URLs contain credentials.
_socket_logger = logging.Logger("baepilot.channel.socket", level=logging.CRITICAL)
_socket_logger.addHandler(logging.NullHandler())
logger = logging.getLogger(__name__)
_DISCORD_FATAL_CODES = frozenset({4004, 4010, 4011, 4012, 4013, 4014})


def socket(url, domain):
    target = urlsplit(url)
    if (
        target.scheme != "wss"
        or not target.hostname
        or not target.hostname.endswith("." + domain)
        or target.username
        or target.port not in (None, 443)
    ):
        raise ValueError("untrusted_gateway")
    return connect(url, proxy=None, logger=_socket_logger, max_size=1_048_576, close_timeout=3)


class Discord(Platform):
    required = ("TOKEN",)
    transport = "gateway"
    default_gateway = "wss://gateway.discord.gg"

    def __init__(self, *args):
        super().__init__(*args)
        self.gateway = self.default_gateway
        self.session = None
        self.sequence = None

    def _reset_session(self):
        self.gateway = self.default_gateway
        self.session = None
        self.sequence = None

    async def read_events(self):
        try:
            async with socket(self.gateway + "/?v=10&encoding=json", "discord.gg") as ws:
                await self._run(ws)
        except ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd else None
            if code in (4007, 4009):
                self._reset_session()
            elif code in _DISCORD_FATAL_CODES:
                self._reset_session()
                logger.error(
                    "connector_auth_paused",
                    extra={"channel": self.account.channel, "error_code": f"discord_{code}"},
                )
                await asyncio.sleep(300)
                return
            raise

    async def _run(self, ws):
        async with asyncio.timeout(15):
            hello = json.loads(await ws.recv())
        if hello["op"] != 10:
            raise ValueError
        interval = hello["d"]["heartbeat_interval"] / 1000
        token = self.secrets["TOKEN"]
        if self.session:
            payload = {
                "op": 6,
                "d": {"token": token, "session_id": self.session, "seq": self.sequence},
            }
        else:
            payload = {
                "op": 2,
                "d": {
                    "token": token,
                    "intents": 1 << 12,
                    "properties": {"os": sys.platform, "browser": "BaePilot", "device": "BaePilot"},
                },
            }
        await ws.send(json.dumps(payload))
        clock = asyncio.get_running_loop().time
        deadline = clock() + random.random() * interval
        acknowledged = True
        while True:
            try:
                async with asyncio.timeout_at(deadline):
                    frame = json.loads(await ws.recv())
            except TimeoutError:
                if not acknowledged:
                    return
                frame = {"op": 1}
            op = frame["op"]
            if op == 1:
                await ws.send(json.dumps({"op": 1, "d": self.sequence}))
                acknowledged = False
                deadline = clock() + interval
            elif op == 11:
                acknowledged = True
            elif op == 7:
                return
            elif op == 9:
                if not frame.get("d"):
                    self._reset_session()
                return
            elif op == 0:
                data = frame["d"]
                if frame["t"] == "READY":
                    check_target(data["user"]["id"], self.account.self_id)
                    self.gateway = data["resume_gateway_url"].rstrip("/")
                    self.session = data["session_id"]
                elif (
                    frame["t"] == "MESSAGE_CREATE"
                    and self.session
                    and not data.get("guild_id")
                    and not data.get("webhook_id")
                    and not data["author"].get("bot")
                    and data["type"] in (0, 19)
                ):
                    has_media = bool(data.get("attachments") or data.get("sticker_items"))
                    await self.receive(
                        data["author"]["id"],
                        data["id"],
                        None if has_media else data.get("content"),
                        chat=data["channel_id"],
                        at=data.get("timestamp"),
                    )
                self.sequence = frame["s"]

    async def transmit(self, intent):
        data = await self.request(
            f"https://discord.com/api/v10/channels/{intent.key.conversation_id}/messages",
            headers={"Authorization": "Bot " + self.secrets["TOKEN"]},
            json={
                "content": intent.text,
                "allowed_mentions": {"parse": []},
                "nonce": intent.send_id[:25],
                "enforce_nonce": True,
            },
        )
        return data["id"]


class DingTalk(Platform):
    transport = "stream"
    required = ("SECRET",)
    base = "https://api.dingtalk.com/v1.0/"
    topic = "/v1.0/im/bot/messages/get"

    async def read_events(self):
        data = await self.request(
            self.base + "gateway/connections/open",
            json={
                "clientId": self.account.self_id,
                "clientSecret": self.secrets["SECRET"],
                "subscriptions": [{"type": "CALLBACK", "topic": self.topic}],
                "ua": "BaePilot",
            },
        )
        url = data["endpoint"] + "?" + urlencode({"ticket": data["ticket"]})
        async with socket(url, "dingtalk.com") as ws:
            async for raw in ws:
                frame = json.loads(raw)
                headers = frame["headers"]
                topic = headers["topic"]
                if frame["type"] == "SYSTEM" and topic == "disconnect":
                    break
                payload = json.loads(frame.get("data") or "{}")
                if frame["type"] == "CALLBACK" and topic == self.topic:
                    if payload.get("robotCode"):
                        check_target(payload["robotCode"], self.account.self_id)
                    if str(payload.get("conversationType")) == "1" and payload.get("senderStaffId"):
                        text = (
                            payload["text"].get("content")
                            if payload.get("msgtype") == "text"
                            and isinstance(payload.get("text"), dict)
                            else None
                        )
                        create_at = payload.get("createAt")
                        await self.receive(
                            payload["senderStaffId"],
                            payload.get("msgId"),
                            text,
                            at=create_at / 1000 if isinstance(create_at, (int, float)) else None,
                        )
                ack = {
                    "code": 200,
                    "message": "OK",
                    "headers": {
                        "contentType": "application/json",
                        "messageId": headers["messageId"],
                    },
                    "data": json.dumps(payload if topic == "ping" else {}),
                }
                await ws.send(json.dumps(ack))

    async def fetch_token(self):
        data = await self.request(
            self.base + "oauth2/accessToken",
            json={"appKey": self.account.self_id, "appSecret": self.secrets["SECRET"]},
        )
        return data["accessToken"], data["expireIn"]

    async def transmit(self, intent):
        data = await self.request(
            self.base + "robot/oToMessages/batchSend",
            headers={"x-acs-dingtalk-access-token": await self.access_token()},
            json={
                "robotCode": self.account.self_id,
                "userIds": [intent.key.conversation_id],
                "msgKey": "sampleText",
                "msgParam": json.dumps({"content": intent.text}, ensure_ascii=False),
            },
        )
        if data.get("invalidStaffIdList") or data.get("flowControlledStaffIdList"):
            raise Rejected
        return data["processQueryKey"]
