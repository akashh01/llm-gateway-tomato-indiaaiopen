"""Sends one record per request towards the trace store, without slowing the request.

request -> list in memory -> Redis Stream -> trace worker -> Postgres
"""

import asyncio
import contextlib
import json
import logging

from redis.asyncio import Redis
from redis.exceptions import RedisError

from tomato.shared.streams import TRACE_STREAM

logger = logging.getLogger(__name__)

MAX_WAITING = 10_000
MAX_STREAM = 1_000_000  # if the worker stays down, drop the oldest rather than fill Redis
BATCH = 100


class TracePublisher:
    def __init__(self, redis: Redis):
        self._redis = redis
        self._waiting: asyncio.Queue[dict] = asyncio.Queue(MAX_WAITING)
        self._dropped = 0
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._waiting.join(), 3)
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        if left := self._waiting.qsize():
            logger.error("traces lost at shutdown count=%d", left)

    def publish(self, trace: dict) -> None:
        """Never waits. If Redis has been down for long, traces are dropped, not requests."""
        try:
            self._waiting.put_nowait(trace)
        except asyncio.QueueFull:
            self._dropped += 1
            if self._dropped % 1000 == 1:
                logger.error("trace queue full dropped=%d", self._dropped)

    async def _run(self) -> None:
        while True:
            batch = [await self._waiting.get()]
            while len(batch) < BATCH and not self._waiting.empty():
                batch.append(self._waiting.get_nowait())
            await self._send(batch)
            for _ in batch:
                self._waiting.task_done()

    async def _send(self, batch: list[dict]) -> None:
        while True:
            try:
                async with self._redis.pipeline(transaction=False) as pipe:
                    for trace in batch:
                        pipe.xadd(TRACE_STREAM, {"trace": json.dumps(trace)},
                                  maxlen=MAX_STREAM, approximate=True)
                    await pipe.execute()
                return
            except RedisError as exc:
                # A resend may repeat a trace. The worker ignores ids it already has.
                logger.error("cannot queue traces count=%d error=%s", len(batch),
                             type(exc).__name__)
                await asyncio.sleep(1)
