"""Event-loop helpers: per-key background jobs and MQTT message callbacks."""

import asyncio
from collections.abc import Awaitable, Callable, Hashable
import logging
from typing import Any


logger = logging.getLogger(__name__)

Job = Callable[[], Awaitable[None]]


class KeyedJobs:
    """Run at most one job per key; a job submitted while its key is busy replaces any queued job."""

    def __init__(self) -> None:
        self._running: dict[Hashable, asyncio.Task[None]] = {}
        self._queued: dict[Hashable, Job] = {}

    def submit(self, key: Hashable, job: Job) -> None:
        """Start job now if key is idle; otherwise queue it to run when key's current job finishes.

        Only the latest queued job per key is kept, so a newer submission replaces an older
        one that hasn't started yet.
        """
        if key in self._running:
            self._queued[key] = job
        else:
            self._running[key] = asyncio.create_task(self._run(key, job))

    async def _run(self, key: Hashable, job: Job | None) -> None:
        try:
            while job is not None:
                try:
                    await job()
                except Exception:
                    logger.exception('Unexpected error in background work')
                job = self._queued.pop(key, None)
        finally:
            del self._running[key]

    async def wait_idle(self) -> None:
        """Wait for all running and queued jobs to finish."""
        while self._running:
            await asyncio.wait(list(self._running.values()))


def add_message_callback(mqttc, topic: str, callback: Callable[[Any], None]) -> None:
    """Call callback(message) for messages on topic, on the running event loop rather than paho's thread."""
    loop = asyncio.get_running_loop()
    mqttc.message_callback_add(
        topic, lambda client, userdata, message: loop.call_soon_threadsafe(callback, message))
