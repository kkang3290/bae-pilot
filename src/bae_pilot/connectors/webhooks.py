"""Direct-message webhooks for Telegram, Slack, LINE and Meta."""

import base64
import hmac
import re
import uuid
from typing import ClassVar

from starlette.responses import JSONResponse, PlainTextResponse

from bae_pilot.connectors.platform import Platform, Rejected, check_target, fresh, verify
from bae_pilot.domain import AppError


def digest(secret, raw):
    return hmac.digest(secret.encode(), raw, "sha256")


class Telegram(Platform):
    def __init__(self, *args):
        super().__init__(*args)
        token = self.secrets["TOKEN"]
        if (
            not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]+", token)
            or token.partition(":")[0] != self.account.self_id
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", self.secrets["SECRET"])
        ):
            raise AppError("invalid_connector_credentials", 400)

    async def webhook(self, request):
        verify(request.headers.get("x-telegram-bot-api-secret-token"), self.secrets["SECRET"])
        msg = (await request.json()).get("message")
        if not msg or msg["chat"]["type"] != "private" or msg["from"].get("is_bot"):
            return
        peer = msg["from"]["id"]
        check_target(msg["chat"]["id"], peer)
        await self.receive(peer, msg["message_id"], msg.get("text"), at=msg.get("date"))

    async def transmit(self, intent):
        data = await self.request(
            f"https://api.telegram.org/bot{self.secrets['TOKEN']}/sendMessage",
            json={"chat_id": intent.key.conversation_id, "text": intent.text},
        )
        if data.get("ok") is False:
            raise Rejected
        if data.get("ok") is True:
            return data["result"]["message_id"]


class Slack(Platform):
    required = ("TOKEN", "SECRET", "TEAM_ID")

    @property
    def installation(self):
        return self.secrets["TEAM_ID"]

    async def webhook(self, request):
        timestamp = request.headers.get("x-slack-request-timestamp")
        fresh(timestamp)
        raw = f"v0:{timestamp}:".encode() + await request.body()
        verify(
            request.headers.get("x-slack-signature"),
            "v0=" + digest(self.secrets["SECRET"], raw).hex(),
        )
        data = await request.json()
        if data["type"] == "url_verification":
            return JSONResponse({"challenge": data["challenge"]})
        if data["type"] != "event_callback":
            return
        check_target(data["team_id"], self.installation)
        msg = data["event"]
        if (
            msg["type"] == "message"
            and msg.get("channel_type") == "im"
            and not msg.get("bot_id")
            and not msg.get("subtype")
        ):
            has_media = bool(msg.get("files") or msg.get("attachments"))
            await self.receive(
                msg["user"],
                data["event_id"],
                None if has_media else msg.get("text"),
                chat=msg["channel"],
                at=float(msg["ts"]),
            )

    async def transmit(self, intent):
        data = await self.request(
            "https://slack.com/api/chat.postMessage",
            headers={"Authorization": f"Bearer {self.secrets['TOKEN']}"},
            json={
                "channel": intent.key.conversation_id,
                "text": intent.text,
                "mrkdwn": False,
                "unfurl_links": False,
                "unfurl_media": False,
            },
        )
        if data.get("ok") is False:
            raise Rejected
        if data.get("ok") is True:
            return data["ts"]


class Line(Platform):
    async def webhook(self, request):
        signature = digest(self.secrets["SECRET"], await request.body())
        verify(request.headers.get("x-line-signature"), base64.b64encode(signature).decode())
        data = await request.json()
        check_target(data["destination"], self.account.self_id)
        for event in data["events"]:
            if (
                event["type"] != "message"
                or event["source"]["type"] != "user"
                or event.get("mode") == "standby"
            ):
                continue
            msg = event["message"]
            await self.receive(
                event["source"]["userId"],
                msg["id"],
                msg.get("text") if msg["type"] == "text" else None,
                at=event["timestamp"] / 1000,
            )

    async def transmit(self, intent):
        data = await self.request(
            "https://api.line.me/v2/bot/message/push",
            headers={
                "Authorization": f"Bearer {self.secrets['TOKEN']}",
                "X-Line-Retry-Key": str(uuid.UUID(intent.send_id)),
            },
            json={
                "to": intent.key.conversation_id,
                "messages": [{"type": "text", "text": intent.text}],
            },
        )
        return data["sentMessages"][0]["id"]


class Meta(Platform):
    required = ("TOKEN", "SECRET", "VERIFY_TOKEN")
    objects: ClassVar[dict[str, str]] = {
        "messenger": "page",
        "instagram": "instagram",
        "whatsapp": "whatsapp_business_account",
    }

    async def challenge(self, request):
        params = request.query_params
        verify(params.get("hub.verify_token"), self.secrets["VERIFY_TOKEN"])
        check_target(params.get("hub.mode"), "subscribe")
        return PlainTextResponse(params["hub.challenge"])

    async def webhook(self, request):
        expected = digest(self.secrets["SECRET"], await request.body())
        verify(request.headers.get("x-hub-signature-256"), "sha256=" + expected.hex())
        data = await request.json()
        check_target(data["object"], self.objects[self.account.channel])
        for entry in data["entry"]:
            if self.account.channel == "whatsapp":
                for change in entry.get("changes", []):
                    if change["field"] != "messages":
                        continue
                    value = change["value"]
                    if value["metadata"]["phone_number_id"] != self.account.self_id:
                        continue
                    for msg in value.get("messages", []):
                        if msg.get("group_id") or msg.get("type") in ("reaction", "system"):
                            continue
                        await self.receive(
                            msg["from"],
                            msg["id"],
                            msg["text"]["body"] if msg["type"] == "text" else None,
                            at=int(msg["timestamp"]),
                        )
            elif entry["id"] == self.account.self_id:
                for event in entry.get("messaging", []):
                    msg = event.get("message")
                    if (
                        not msg
                        or msg.get("is_echo")
                        or msg.get("is_deleted")
                        or event["recipient"]["id"] != self.account.self_id
                    ):
                        continue
                    has_media = bool(msg.get("attachments"))
                    await self.receive(
                        event["sender"]["id"],
                        msg["mid"],
                        None if has_media else msg.get("text"),
                        at=event["timestamp"] / 1000,
                    )

    async def transmit(self, intent):
        channel = self.account.channel
        host = "graph.instagram.com" if channel == "instagram" else "graph.facebook.com"
        peer = intent.key.conversation_id
        if channel == "whatsapp":
            body = {
                "messaging_product": "whatsapp",
                "to": peer,
                "type": "text",
                "text": {"body": intent.text},
            }
        else:
            body = {"recipient": {"id": peer}, "message": {"text": intent.text}}
            if channel == "messenger":
                body["messaging_type"] = "RESPONSE"
        data = await self.request(
            f"https://{host}/v25.0/{self.account.self_id}/messages",
            headers={"Authorization": f"Bearer {self.secrets['TOKEN']}"},
            json=body,
        )
        if data.get("error"):
            raise Rejected
        return data["messages"][0]["id"] if channel == "whatsapp" else data["message_id"]
