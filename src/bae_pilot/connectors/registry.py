"""One instance and credential set per external account. Mock remains local."""

import asyncio

import httpx
from starlette.responses import JSONResponse

from bae_pilot.connectors.china import QQ, Feishu, WeCom
from bae_pilot.connectors.streams import DingTalk, Discord
from bae_pilot.connectors.webhooks import Line, Meta, Slack, Telegram
from bae_pilot.connectors.wechat import WeChatConnector
from bae_pilot.domain import AppError, Capabilities

PLATFORMS = {
    "discord": Discord,
    "dingtalk": DingTalk,
    "qq": QQ,
    "wechat": WeChatConnector,
    "wecom": WeCom,
    "feishu": Feishu,
    "lark": Feishu,
    "telegram": Telegram,
    "slack": Slack,
    "line": Line,
    "whatsapp": Meta,
    "messenger": Meta,
    "instagram": Meta,
}


class Platforms:
    def __init__(self, runtime, transport=None):
        self.runtime = runtime
        self.http = transport
        self.accounts = {}
        self.tasks = []

    def configure(self):
        callback_keys = set()
        identities = set()
        for account in self.runtime.settings.accounts:
            if account.channel == "mock":
                continue
            factory = PLATFORMS.get(account.channel)
            if factory is None:
                raise AppError("unsupported_connector", 400)
            if self.http is None:
                self.http = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
            adapter = factory(self.runtime, account, self.http)
            if isinstance(adapter, (Telegram, QQ)):
                # These callbacks can lack a recipient bot ID. Their verification
                # keys must uniquely identify the account.
                key = (
                    adapter.key.public_key().public_bytes_raw()
                    if isinstance(adapter, QQ)
                    else adapter.secrets["SECRET"]
                )
                if key in callback_keys:
                    raise AppError(f"duplicate_{account.channel}_secret", 400)
                callback_keys.add(key)
            identity = account.channel, account.self_id, adapter.installation
            if identity in identities:
                raise AppError("duplicate_connector_identity", 400)
            identities.add(identity)
            self.accounts[account.channel, account.account_id] = adapter

    async def bind(self):
        if self.accounts:
            await self.runtime.store.bind_accounts(
                (adapter.account, adapter.installation) for adapter in self.accounts.values()
            )

    def start(self):
        for adapter in self.accounts.values():
            if adapter.transport != "webhook":
                self.tasks.append(asyncio.create_task(adapter.listen()))

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()

    async def close(self):
        if self.tasks:
            await self.stop()
        self.accounts.clear()
        if self.http is not None:
            await self.http.aclose()
            self.http = None

    def report(self):
        configured = set()
        for (channel, account), adapter in self.accounts.items():
            configured.add(channel)
            yield {
                **adapter.capabilities.model_dump(),
                "account_id": account,
                "transport": adapter.transport,
            }
        for channel in sorted(PLATFORMS.keys() - configured):
            yield Capabilities(
                channel=channel, available=False, reason="not_configured"
            ).model_dump()

    async def webhook(self, channel, account_id, request):
        adapter = self.accounts.get((channel, account_id))
        if adapter is None or adapter.transport != "webhook":
            raise AppError("webhook_not_found", 404)
        try:
            if request.method == "GET":
                if not hasattr(adapter, "challenge"):
                    raise AppError("method_not_allowed", 405)
                return await adapter.challenge(request)
            response = await adapter.webhook(request)
            return response if response is not None else JSONResponse({"ok": True})
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            OverflowError,
            OSError,
            RecursionError,
        ):
            raise AppError("invalid_webhook_payload", 400) from None
