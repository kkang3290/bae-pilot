"""Shared synthetic inputs and ordinary runtime lifecycle; never used by production."""

import asyncio
import time
from contextlib import asynccontextmanager
from copy import deepcopy

from bae_pilot.config import Settings
from bae_pilot.domain import IncomingEvent
from bae_pilot.models.context import prepare_context
from bae_pilot.models.fake import FakeProvider
from bae_pilot.services.runtime import Runtime


class RecordingProvider(FakeProvider):
    """Capture real graph requests and optionally script only the external model output."""

    def __init__(self, **responses):
        self.calls = []
        self.responses = {role: list(items) for role, items in responses.items()}

    async def complete(self, role, context, schema):
        self.calls.append((role, deepcopy(context)))
        if self.responses.get(role):
            return self.responses[role].pop(0)
        return await super().complete(role, context, schema)


def message_body(**changes):
    return {
        "account_id": "demo-account",
        "conversation_id": "demo-chat",
        "event_id": "one",
        "sender_id": "peer",
        "text": "你好",
        **changes,
    }


def message(text="你好", **changes):
    return IncomingEvent(**message_body(text=text, **changes))


@asynccontextmanager
async def running(db_config, *, provider=None, clock=time.time, **options):
    defaults = {"debounce_s": 0, "min_send_interval_s": 0}
    settings = Settings(**{**db_config, **defaults, **options})
    instance = Runtime(settings, provider=provider, clock=clock)
    await instance.start(worker=False)
    try:
        yield instance
    finally:
        await instance.close()


class Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


async def say(r, name, text, **fields):
    accepted = await r.ingest(message(text, event_id=str(name), **fields))
    await r.drain()
    return accepted.record_id


def change(
    source,
    quote,
    *,
    topic="饮品",
    category="preference",
    subject="peer",
    action="remember",
    content=None,
):
    return {
        "category": category,
        "subject": subject,
        "topic": topic,
        "action": action,
        "content": content or quote,
        "source_event_id": source,
        "quote": quote,
    }


def raw(record_id, text, *, direction="inbound"):
    return {
        "record_id": record_id,
        "direction": direction,
        "origin": "peer" if direction == "inbound" else "bot",
        "message_type": "text",
        "text": text,
    }


def inputs(messages, **extra):
    return {
        "messages": messages,
        "memories": [],
        "style": "自然",
        "history_window": 40,
        "memory_version": 0,
        **extra,
    }


def pack(context, *, required_ids, max_chars=1600, role="talk", state=None):
    return prepare_context(
        context, role=role, state=state or {}, required_ids=required_ids, max_chars=max_chars
    )


SUBJECTS = [
    "我刚下班",
    "路上有点堵",
    "马上回来",
    "刚吃过饭",
    "我记住了",
    "睡个午觉",
    "出门买花",
    "风好大",
]
CASUAL = [f"嗯嗯\n{s}呀～🌷" for s in SUBJECTS]


async def manual(r, samples, prefix="manual", **fields):
    events = []
    for i, text in enumerate(samples):
        event = message(
            text,
            **{
                "sender_id": "self",
                "direction": "outbound",
                "origin": "human",
                "event_id": f"{prefix}-{i}",
                **fields,
            },
        )
        await r.ingest(event)
        events.append(event)
    return events


async def resume(r):
    key = message().key
    state = await r.store.conversation(key)
    assert state["mode"] == "handoff"
    await r.change_mode(key, "auto", state["revision"])


async def ask(r, name, text):
    await say(r, name, text)
    return (await r.store.outbox(message().key))[-1]["text"]


async def start_sends(runtime):
    """Finish this generation batch and launch dispatch, leaving sends in flight."""
    await runtime.tick()
    await asyncio.gather(*runtime.scheduler.tasks)
    return await runtime.tick()
