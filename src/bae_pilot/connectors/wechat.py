"""Tencent iLink bot polling. This is a bot inbox, not the user's personal chat history."""

import asyncio
import base64
import hashlib
import logging
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bae_pilot import __version__
from bae_pilot.connectors.platform import Platform, Rejected

logger = logging.getLogger(__name__)


class WeChatConnector(Platform):
    required = ("TOKEN",)
    transport = "long_poll"
    poll_interval = 0.0

    def __init__(self, *args):
        super().__init__(*args)
        self.cipher = AESGCM(
            hashlib.sha256(b"baepilot-ilink-context\0" + self.secrets["TOKEN"].encode()).digest()
        )

    async def _call(self, method, **body):
        headers = {
            "AuthorizationType": "ilink_bot_token",
            "Authorization": "Bearer " + self.secrets["TOKEN"],
            "X-WECHAT-UIN": base64.b64encode(str(secrets.randbits(32)).encode()).decode(),
            "iLink-App-Id": "bot",
            "iLink-App-ClientVersion": str(0x030001),
        }
        body["base_info"] = {
            "channel_version": "3.0.1/bae-pilot-" + __version__,
            "bot_agent": "BaePilot/" + __version__,
        }
        return await self.request(
            "https://ilinkai.weixin.qq.com/ilink/bot/" + method,
            headers=headers,
            json=body,
            timeout_s=50 if method == "getupdates" else 15,
        )

    async def read_events(self):
        store = self.runtime.store
        page = await self._call(
            "getupdates", get_updates_buf=await store.connector_cursor(self.account)
        )
        if -14 in (page.get("ret"), page.get("errcode")):
            logger.warning(
                "connector_auth_paused",
                extra={"channel": self.account.channel, "error_code": "session_expired"},
            )
            await asyncio.sleep(3600)
            return
        if page.get("ret") or page.get("errcode"):
            raise Rejected
        for msg in page.get("msgs", []):
            peer = msg.get("from_user_id")
            if (
                msg.get("message_type") != 1
                or msg.get("group_id")
                or not peer
                or msg.get("to_user_id") not in (None, "", self.account.self_id)
                or msg.get("message_state", 2) != 2
            ):
                continue
            items = msg.get("item_list", [])
            parts = [
                item["text_item"]["text"]
                for item in items
                if isinstance(item, dict)
                and item.get("type") == 1
                and isinstance(item.get("text_item"), dict)
                and isinstance(item["text_item"].get("text"), str)
            ]
            token = msg.get("context_token")
            nonce = secrets.token_bytes(12)
            context = (
                nonce + self.cipher.encrypt(nonce, token.encode(), peer.encode()) if token else None
            )
            source = next(
                (
                    value
                    for value in (msg.get("message_id"), msg.get("client_id"), msg.get("seq"))
                    if value is not None and value != ""
                ),
                None,
            )
            await self.receive(
                peer,
                source,
                "\n".join(parts) if items and len(parts) == len(items) and token else None,
                at=msg["create_time_ms"] / 1000 if msg.get("create_time_ms") else None,
                reply_context=context,
            )
        if page.get("get_updates_buf"):
            await store.save_connector_cursor(self.account, page["get_updates_buf"])

    async def transmit(self, intent):
        context = await self.runtime.store.reply_context(intent)
        peer = intent.key.conversation_id
        if not context:
            raise Rejected
        try:
            token = self.cipher.decrypt(context[:12], context[12:], peer.encode()).decode()
        except InvalidTag:
            raise Rejected from None
        result = await self._call(
            "sendmessage",
            msg={
                "from_user_id": "",
                "to_user_id": peer,
                "client_id": intent.send_id,
                "message_type": 2,
                "message_state": 2,
                "context_token": token,
                "item_list": [{"type": 1, "text_item": {"text": intent.text}}],
            },
        )
        if result.get("ret") or result.get("errcode"):
            raise Rejected
        if result.get("ret") == 0:
            return result.get("message_id") or intent.send_id
