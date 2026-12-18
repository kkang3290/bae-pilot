"""Shared boundaries for account-scoped, direct-message adapters."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from datetime import UTC, datetime
from functools import cached_property

import httpx

from bae_pilot.domain import (
    IDENTIFIER_PATTERN,
    AppError,
    Capabilities,
    ConversationKey,
    DeliveryResult,
    IncomingEvent,
)

logger = logging.getLogger(__name__)
IDENTIFIER = re.compile(IDENTIFIER_PATTERN)
MAX_RESPONSE_BYTES = 1_048_576


def verify(actual, expected):
    if not isinstance(actual, str) or not hmac.compare_digest(actual.encode(), expected.encode()):
        raise AppError("invalid_webhook_signature", 401)


def check_target(actual, expected):
    if actual != expected:
        raise AppError("wrong_webhook_account", 403)


def fresh(value):
    if (
        not value
        or not value.isascii()
        or not value.isdecimal()
        or abs(time.time() - int(value)) > 300
    ):
        raise AppError("stale_webhook", 401)


def event_id(value):
    """Opaque message IDs are never used as addresses."""
    if value is None or value == "":
        raise ValueError("missing message ID")
    raw = str(value)
    if IDENTIFIER.fullmatch(raw) and not raw.startswith(("sha256-", "sent-")):
        return raw
    return "sha256-" + hashlib.sha256(raw.encode()).hexdigest()


class Rejected(Exception):
    """Explicit refusal by the platform, or a local failure before a send."""


class TokenExpired(Rejected):
    """Access token was rejected by the platform and can be refreshed once."""


class RateLimited(Exception):
    """Platform returned HTTP 429; the request was not accepted and token stays valid."""


class Platform:
    transport = "webhook"
    required = ("TOKEN", "SECRET")
    installation = ""
    poll_interval = 1.0

    def __init__(self, runtime, account, http):
        self.runtime = runtime
        self.account = account
        self.http = http
        self.secrets = {k: os.environ.get(f"{account.env_prefix}_{k}", "") for k in self.required}
        if not account.env_prefix or not all(v.strip() for v in self.secrets.values()):
            raise AppError("connector_credentials_missing", 400)
        self.capabilities = Capabilities(
            channel=account.channel, available=True, receives_events=True, send_text=True
        )
        self._expires = 0.0
        self._token = None

    @cached_property
    def _token_lock(self):
        # Only adapters with expiring access tokens need a refresh lock.
        return asyncio.Lock()

    async def receive(self, peer, source, text, *, chat=None, at=None, reply_context=None):
        if peer is None or peer == "" or source is None or source == "":
            return
        if str(peer) == self.account.self_id:
            return
        conversation = str(peer if chat is None else chat)
        # An unaddressable peer cannot be allowlisted. Skip only this update
        # so it cannot prevent a batch or long-poll cursor from advancing.
        if not IDENTIFIER.fullmatch(conversation) or not IDENTIFIER.fullmatch(str(peer)):
            return
        key = ConversationKey(
            channel=self.account.channel,
            account_id=self.account.account_id,
            conversation_id=conversation,
        )
        if not self.runtime.settings.rule_for(key):
            return
        if isinstance(at, (int, float)):
            at = datetime.fromtimestamp(at, UTC)
        supported = (
            isinstance(text, str) and text.strip() and len(text) <= 4000 and "\0" not in text
        )
        event = IncomingEvent(
            **key.model_dump(),
            sender_id=str(peer),
            event_id=event_id(source),
            occurred_at=at,
            message_type="text" if supported else "unsupported",
            text=text if supported else "",
        )
        await self.runtime.ingest(
            event, bound_channel=self.account.channel, reply_context=reply_context
        )

    async def request(self, url, *, timeout_s=15, method="POST", **kwargs):
        # Use the HTTP transport directly. Some platform URLs contain secrets and
        # must never appear in httpx's normal request logs. No redirects or retries.
        request = httpx.Request(method, url, **kwargs)
        async with asyncio.timeout(timeout_s):
            response = await self.http.handle_async_request(request)
            try:
                if response.status_code == 429:
                    raise RateLimited
                if response.status_code == 401 and hasattr(self, "fetch_token"):
                    raise TokenExpired
                # A timeout or idempotency conflict may follow an accepted send.
                if 400 <= response.status_code < 500 and response.status_code not in (408, 409):
                    raise Rejected
                if not response.is_success:
                    raise ValueError("unconfirmed")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise ValueError("response_too_large")
                return json.loads(body)
            finally:
                await response.aclose()

    async def access_token(self):
        async with self._token_lock:
            now = time.monotonic()
            if now >= self._expires:
                try:
                    token, ttl = await self.fetch_token()
                    if not token:
                        raise Rejected
                    self._expires = now + max(0, int(ttl) - 120)
                    self._token = token
                except Exception:
                    raise Rejected from None
            return self._token

    async def _invalidate_token(self, stale_token):
        async with self._token_lock:
            if self._token == stale_token:
                self._expires = 0.0

    async def send(self, intent):
        key = intent.key
        settings = self.runtime.settings
        if settings.account_for(key) != self.account or not settings.rule_for(key):
            return DeliveryResult(status="failed", reason="not_authorized")
        can_refresh = hasattr(self, "fetch_token")
        for attempt in range(2):
            used_token = self._token if can_refresh else None
            had_cached_token = (
                can_refresh and used_token is not None and time.monotonic() < self._expires
            )
            try:
                receipt = await self.transmit(intent)
                if type(receipt) is int and receipt > 0:
                    receipt = str(receipt)
                if isinstance(receipt, str) and receipt.strip() and "\0" not in receipt:
                    return DeliveryResult(status="sent", external_message_id=receipt)
                break
            except TokenExpired:
                if can_refresh:
                    await self._invalidate_token(used_token)
                if attempt == 0 and had_cached_token:
                    continue
                return DeliveryResult(status="failed", reason="platform_rejected")
            except RateLimited:
                return DeliveryResult(status="failed", reason="platform_rate_limited")
            except Rejected:
                return DeliveryResult(status="failed", reason="platform_rejected")
            except Exception:
                # Never log exception strings, request URLs or response bodies.
                logger.warning("connector_send_unconfirmed", extra={"channel": key.channel})
                break
        return DeliveryResult(status="unknown", reason="send_unconfirmed")

    async def query(self, send_id):
        raise AppError("delivery_query_unavailable", 501)

    async def listen(self):
        delay = 1.0
        while True:
            try:
                await self.read_events()
                delay = 1.0
                if self.poll_interval:
                    await asyncio.sleep(self.poll_interval)
            except Exception as exc:
                logger.warning(
                    "connector_disconnected",
                    extra={"channel": self.account.channel, "error_code": type(exc).__name__},
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
