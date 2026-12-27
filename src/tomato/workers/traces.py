"""Moves traces from the Redis queue into Postgres, in batches.

    uv run python -m tomato.workers.traces

A trace leaves the queue only after it is saved, so stopping this worker loses nothing:
traces wait in Redis until it is back. It also deletes expired cache entries.
"""

import asyncio
import json
import logging
import os
import socket
import time
from datetime import datetime
from decimal import Decimal

import asyncpg
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError

from tomato.shared import db, streams
from tomato.shared.config import Settings
from tomato.shared.logs import configure_logging
from tomato.shared.streams import TRACE_STREAM

logger = logging.getLogger("tomato.workers.traces")  # __name__ is "__main__" when run

GROUP = "trace-writers"
BATCH = 200
WAIT_MS = 1000
ABANDONED_MS = 30_000  # another worker's batch untouched for this long is taken over

COLUMNS = [
    "request_id", "created_at", "month", "team_id", "key_id", "requested_model", "policy",
    "provider", "model", "stream", "status", "outcome", "fallback", "attempts", "prompt_tokens",
    "completion_tokens", "total_tokens", "cost_inr", "usage_estimated", "first_token_ms",
    "latency_ms", "redactions", "output_repaired", "cache", "cache_similarity",
    "prompt", "prompt_version", "run_id", "checks",
]
INSERT = f"""INSERT INTO traces ({", ".join(COLUMNS)})
             VALUES ({", ".join(f"${i}" for i in range(1, len(COLUMNS) + 1))})
             ON CONFLICT (request_id) DO NOTHING"""

CLEANUP_EVERY_S = 60
EXPIRED = """DELETE FROM cache_entries c USING teams t
             WHERE t.id = c.team_id
               AND c.created_at < now() - make_interval(secs => t.cache_ttl_s)"""

Entry = tuple[str, dict[str, str]]


async def run(settings: Settings) -> None:
    pool = await db.connect(settings.database_url, settings.db_pool_size)
    redis = streams.connect(settings.redis_url, timeout_s=5)
    consumer = f"{socket.gethostname()}-{os.getpid()}"
    logger.info("trace worker started consumer=%s", consumer)
    ready = False
    next_cleanup = 0.0
    try:
        while True:
            try:
                if not ready:
                    await _create_group(redis)
                    ready = True
                if time.monotonic() >= next_cleanup:
                    await pool.execute(EXPIRED)
                    next_cleanup = time.monotonic() + CLEANUP_EVERY_S
                if entries := await _next_batch(redis, consumer):
                    await _save(pool, entries)
                    ids = [entry_id for entry_id, _ in entries]
                    async with redis.pipeline(transaction=True) as pipe:
                        pipe.xack(TRACE_STREAM, GROUP, *ids)
                        pipe.xdel(TRACE_STREAM, *ids)
                        await pipe.execute()
                    logger.info("traces saved count=%d", len(entries))
            except (RedisError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError,
                    TimeoutError) as exc:
                # Nothing was acknowledged, so the batch is picked up again later.
                logger.error("trace worker retrying error=%s", type(exc).__name__)
                ready = False
                await asyncio.sleep(1)
    finally:
        await redis.aclose()
        await pool.close()


async def _create_group(redis: Redis) -> None:
    try:
        await redis.xgroup_create(TRACE_STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):  # it already exists
            raise


async def _next_batch(redis: Redis, consumer: str) -> list[Entry]:
    abandoned = await redis.xautoclaim(
        TRACE_STREAM, GROUP, consumer, min_idle_time=ABANDONED_MS, count=BATCH)
    if abandoned[1]:
        return abandoned[1]
    fresh = await redis.xreadgroup(
        GROUP, consumer, {TRACE_STREAM: ">"}, count=BATCH, block=WAIT_MS)
    if not fresh:
        return []
    # redis-py answers with a dict or a list of pairs, depending on the protocol version.
    if isinstance(fresh, dict):
        batches = next(iter(fresh.values()))
        return batches[0] if batches and isinstance(batches[0], list) else batches
    return fresh[0][1]


async def _save(pool: asyncpg.Pool, entries: list[Entry]) -> None:
    rows = [_to_row(json.loads(fields["trace"])) for _, fields in entries]
    try:
        await pool.executemany(INSERT, rows)
    except asyncpg.DataError:
        # One bad trace must not block the others forever.
        for row in rows:
            try:
                await pool.execute(INSERT, *row)
            except asyncpg.DataError:
                logger.exception("trace dropped request_id=%s", row[0])


def _to_row(trace: dict) -> list:
    trace["created_at"] = datetime.fromisoformat(trace["created_at"])
    trace["cost_inr"] = Decimal(trace["cost_inr"])
    # .get, because traces queued by an older gateway lack the newer columns.
    return [trace.get(column) for column in COLUMNS]


if __name__ == "__main__":
    settings = Settings()
    configure_logging(settings.log_level)
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        pass
