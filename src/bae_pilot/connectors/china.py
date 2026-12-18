"""Signed callbacks for QQ C2C bots, Feishu/Lark apps and WeCom enterprise agents."""

import base64
import hashlib
import json
import xml.etree.ElementTree as ET

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7
from starlette.responses import JSONResponse, PlainTextResponse

from bae_pilot.connectors.platform import (
    Platform,
    Rejected,
    TokenExpired,
    check_target,
    fresh,
    verify,
)
from bae_pilot.domain import AppError


def decrypt(key, iv, ciphertext, block):
    decoder = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decoder.update(ciphertext) + decoder.finalize()
    unpad = PKCS7(block).unpadder()
    return unpad.update(padded) + unpad.finalize()


class QQ(Platform):
    required = ("SECRET",)

    def __init__(self, *args):
        super().__init__(*args)
        seed = (self.secrets["SECRET"].encode() * 32)[:32]
        self.key = Ed25519PrivateKey.from_private_bytes(seed)

    async def webhook(self, request):
        if "x-bot-appid" in request.headers:
            check_target(request.headers["x-bot-appid"], self.account.self_id)
        stamp = request.headers.get("x-signature-timestamp")
        fresh(stamp)
        try:
            signature = bytes.fromhex(request.headers.get("x-signature-ed25519", ""))
            self.key.public_key().verify(signature, stamp.encode() + await request.body())
        except (InvalidSignature, ValueError):
            raise AppError("invalid_webhook_signature", 401) from None
        payload = await request.json()
        if payload["op"] == 13:
            data = payload["d"]
            plain = data["plain_token"]
            signature = self.key.sign((data["event_ts"] + plain).encode())
            return JSONResponse({"plain_token": plain, "signature": signature.hex()})
        if payload["op"] == 1:
            return JSONResponse({"op": 11, "d": int(payload["d"])})
        if payload["op"] == 0 and payload.get("t") == "C2C_MESSAGE_CREATE":
            msg = payload["d"]
            if not msg["author"].get("bot"):
                has_media = bool(msg.get("attachments"))
                await self.receive(
                    msg["author"]["user_openid"],
                    msg["id"],
                    None if has_media else msg.get("content"),
                    at=msg.get("timestamp"),
                    reply_context=msg["id"].encode(),
                )
        return JSONResponse({"op": 12, "d": 0})

    async def fetch_token(self):
        data = await self.request(
            "https://bots.qq.com/app/getAppAccessToken",
            json={"appId": self.account.self_id, "clientSecret": self.secrets["SECRET"]},
        )
        return data["access_token"], data["expires_in"]

    async def transmit(self, intent):
        source = await self.runtime.store.reply_context(intent)
        if not source:
            raise Rejected
        data = await self.request(
            f"https://api.sgroup.qq.com/v2/users/{intent.key.conversation_id}/messages",
            headers={
                "Authorization": "QQBot " + await self.access_token(),
                "X-Union-Appid": self.account.self_id,
            },
            json={"msg_type": 0, "content": intent.text, "msg_id": source.decode(), "msg_seq": 1},
        )
        if data.get("code"):
            raise Rejected
        return data["id"]


class Feishu(Platform):
    required = ("SECRET", "VERIFY_TOKEN", "ENCRYPT_KEY")

    def __init__(self, *args):
        super().__init__(*args)
        host = "open.feishu.cn" if self.account.channel == "feishu" else "open.larksuite.com"
        self.base = f"https://{host}/open-apis/"

    async def webhook(self, request):
        key = self.secrets["ENCRYPT_KEY"].encode()
        signature = request.headers.get("x-lark-signature")
        if signature is not None:
            stamp = request.headers.get("x-lark-request-timestamp")
            fresh(stamp)
            nonce = request.headers["x-lark-request-nonce"]
            expected = hashlib.sha256(
                (stamp + nonce).encode() + key + await request.body()
            ).hexdigest()
            verify(signature, expected)
        cipher = base64.b64decode((await request.json())["encrypt"], validate=True)
        # URL verification may arrive without signature headers. It still needs
        # an encrypted body and the app's verification token.
        data = json.loads(decrypt(hashlib.sha256(key).digest(), cipher[:16], cipher[16:], 128))
        if data.get("type") == "url_verification":
            verify(data.get("token"), self.secrets["VERIFY_TOKEN"])
            return JSONResponse({"challenge": data["challenge"]})
        if signature is None:
            raise AppError("invalid_webhook_signature", 401)
        header = data["header"]
        verify(header.get("token"), self.secrets["VERIFY_TOKEN"])
        check_target(header["app_id"], self.account.self_id)
        if header["event_type"] != "im.message.receive_v1":
            return
        sender = data["event"]["sender"]
        msg = data["event"]["message"]
        if sender["sender_type"] != "user" or msg["chat_type"] != "p2p":
            return
        text = json.loads(msg["content"])["text"] if msg["message_type"] == "text" else None
        await self.receive(
            sender["sender_id"]["open_id"],
            msg["message_id"],
            text,
            chat=msg["chat_id"],
            at=int(msg["create_time"]) / 1000,
        )

    async def fetch_token(self):
        data = await self.request(
            self.base + "auth/v3/tenant_access_token/internal",
            json={"app_id": self.account.self_id, "app_secret": self.secrets["SECRET"]},
        )
        return data["tenant_access_token"], data["expire"]

    async def transmit(self, intent):
        data = await self.request(
            self.base + "im/v1/messages",
            params={"receive_id_type": "chat_id"},
            headers={"Authorization": "Bearer " + await self.access_token()},
            json={
                "receive_id": intent.key.conversation_id,
                "msg_type": "text",
                "uuid": intent.send_id,
                "content": json.dumps({"text": intent.text}, ensure_ascii=False),
            },
        )
        if data["code"] in (99991663, 99991664, 99991668):
            raise TokenExpired
        if data["code"] != 0:
            raise Rejected
        return data["data"]["message_id"]


def parse_xml(raw):
    text = raw.decode("utf-8")
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ValueError
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        raise ValueError from None


class WeCom(Platform):
    required = ("SECRET", "VERIFY_TOKEN", "AES_KEY", "AGENT_ID")
    base = "https://qyapi.weixin.qq.com/cgi-bin/"

    def __init__(self, *args):
        super().__init__(*args)
        try:
            self.key = base64.b64decode(self.secrets["AES_KEY"] + "=", validate=True)
            self.agent = int(self.secrets["AGENT_ID"])
            self.installation = str(self.agent)
            if len(self.key) != 32 or self.agent <= 0:
                raise ValueError
        except ValueError:
            raise AppError("invalid_connector_credentials", 400) from None

    def decode(self, params, encoded):
        stamp = params["timestamp"]
        fresh(stamp)
        parts = [self.secrets["VERIFY_TOKEN"], stamp, params["nonce"], encoded]
        expected = hashlib.sha1("".join(sorted(parts)).encode()).hexdigest()
        verify(params.get("msg_signature"), expected)
        raw = decrypt(self.key, self.key[:16], base64.b64decode(encoded, validate=True), 256)
        end = 20 + int.from_bytes(raw[16:20], "big")
        check_target(raw[end:], self.account.self_id.encode())
        return raw[20:end]

    async def challenge(self, request):
        params = request.query_params
        return PlainTextResponse(self.decode(params, params["echostr"]))

    async def webhook(self, request):
        outer = parse_xml(await request.body())
        msg = parse_xml(self.decode(request.query_params, outer.findtext("Encrypt")))
        check_target(msg.findtext("ToUserName"), self.account.self_id)
        check_target(msg.findtext("AgentID"), str(self.agent))
        if msg.findtext("MsgType") != "event" and not msg.findtext("ChatId"):
            peer = msg.findtext("FromUserName")
            if peer == "@all":
                raise ValueError
            await self.receive(
                peer,
                msg.findtext("MsgId"),
                msg.findtext("Content") if msg.findtext("MsgType") == "text" else None,
                at=int(msg.findtext("CreateTime")),
            )
        return PlainTextResponse("success")

    async def fetch_token(self):
        data = await self.request(
            self.base + "gettoken",
            method="GET",
            params={"corpid": self.account.self_id, "corpsecret": self.secrets["SECRET"]},
        )
        return data["access_token"], data["expires_in"]

    async def transmit(self, intent):
        if intent.key.conversation_id == "@all" or len(intent.text.encode()) > 2048:
            raise Rejected
        data = await self.request(
            self.base + "message/send",
            params={"access_token": await self.access_token()},
            json={
                "touser": intent.key.conversation_id,
                "agentid": self.agent,
                "msgtype": "text",
                "text": {"content": intent.text},
            },
        )
        if data["errcode"] in (40014, 41001, 42001):
            raise TokenExpired
        if data["errcode"] or data.get("invaliduser") or data.get("unlicenseduser"):
            raise Rejected
        return data["msgid"]
