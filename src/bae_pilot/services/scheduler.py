"""Bounded asynchronous work. Postgres owns the queues, this process owns running tasks."""

import asyncio
import logging
from collections import Counter
from contextlib import suppress

from bae_pilot.domain import AppError

logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, runtime):
        self.runtime = runtime
        self._gate = asyncio.Lock()
        self._running = {"process": {}, "send": {}, "memory": {}}
        self._sending_channels = {}
        self._next_due = None
        self._limits = {
            a.channel: runtime.settings.channel_limit(a.channel) for a in runtime.settings.accounts
        }
        self._progress = asyncio.Event()
        self._worker = None
        self._closing = False

    @property
    def tasks(self):
        return tuple(task for lane in self._running.values() for task in lane.values())

    @property
    def worker_alive(self):
        return self._worker is not None and not self._worker.done()

    def start(self):
        self._closing = False
        self._worker = asyncio.create_task(self._loop(), name="baepilot-worker")

    def _completed(self, _task):
        self._progress.set()
        self.runtime.wake.set()

    def _start(self, kind, scope, coroutine):
        task = asyncio.create_task(coroutine, name="baepilot-" + kind)
        self._running[kind][scope] = task
        task.add_done_callback(self._completed)

    def _reap(self):
        for kind, lane in self._running.items():
            for scope, task in tuple(lane.items()):
                if task.done():
                    del lane[scope]
                    if kind == "send":
                        del self._sending_channels[scope]
                    if task.cancelled():
                        continue
                    exc = task.exception()
                    if exc is not None:
                        code = exc.code if isinstance(exc, AppError) else type(exc).__name__
                        logger.error("worker_task_failed", extra={"kind": kind, "error_code": code})

    def _channel_slots(self):
        # A nonzero time interval permits one new claim per scheduling round.
        active = Counter(self._sending_channels.values())
        slots = {}
        for channel, limit in self._limits.items():
            available = limit.max_parallel - active[channel]
            slots[channel] = min(available, 1) if limit.min_interval_s else available
        return slots

    async def tick(self):
        """Select eligible work even if another queue or channel is saturated."""
        async with self._gate:
            if self._closing:
                return 0
            self._reap()
            runtime = self.runtime
            config = runtime.settings
            generating, sending, memory = (self._running[k] for k in ("process", "send", "memory"))
            # A late send receipt is part of the next turn's history. Memory
            # operates on a versioned prefix and may overlap either task.
            work = await runtime.store.poll(
                runtime.clock(),
                generation_slots=config.max_parallel - len(generating),
                memory_slots=config.max_parallel_memory - len(memory),
                send_slots=config.max_parallel_sends - len(sending),
                busy=generating.keys() | sending.keys(),
                memory_busy=memory.keys(),
                channel_slots=self._channel_slots(),
            )
            self._next_due = work["next_due"]
            jobs = work["jobs"] or []
            deliveries = work["deliveries"] or []
            for job in jobs:
                self._start(job["kind"], job["scope"], runtime._run_job(job))
            for row in deliveries:
                scope = row["scope"]
                self._sending_channels[scope] = row["channel"]
                self._start("send", scope, runtime.dispatch.send_pending(row["send_id"], scope))
            return len(jobs) + len(deliveries)

    async def drain(self, max_rounds=10000):
        """Run currently due work, without waiting for a slow peer to finish a batch."""
        for _ in range(max_rounds):
            self._progress.clear()
            await self.tick()
            if not self.tasks:
                return
            await self._progress.wait()
        raise AppError("drain_budget_exhausted", 503)

    async def _loop(self):
        while not self._closing:
            self.runtime.wake.clear()
            # Events wake us immediately. The database supplies the next
            # debounce, retry or throttle deadline. Periodically recheck the clock.
            delay = 5.0
            try:
                await self.tick()
                if self._next_due is not None:
                    delay = min(delay, max(0.001, self._next_due - self.runtime.clock()))
            except Exception as exc:
                code = exc.code if isinstance(exc, AppError) else type(exc).__name__
                logger.error("scheduler_failed", extra={"error_code": code})
                if self.runtime.store is None or self.runtime.store.db.closed:
                    return
                delay = 1.0
            with suppress(TimeoutError):
                await asyncio.wait_for(self.runtime.wake.wait(), timeout=delay)

    async def close(self):
        self._closing = True
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        async with self._gate:
            tasks = self.tasks
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for lane in self._running.values():
                lane.clear()
            self._sending_channels.clear()
            self._progress.set()
