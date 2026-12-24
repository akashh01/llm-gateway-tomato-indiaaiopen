"""Requests per minute and monthly budgets, counted in Redis.

A request's cost is only known afterwards, so admitting it places a *hold* for an
estimate, and settling it swaps the hold for the real cost. Holds count against the
budget, which is what stops many parallel requests from all passing the same check.

Money is counted in whole millionths of a rupee, to avoid rounding drift.
"""

import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

import asyncpg
from redis.asyncio import Redis
from redis.exceptions import RedisError

from tomato.gateway.auth import DB_ERRORS
from tomato.gateway.errors import BudgetExceeded, RateLimitExceeded
from tomato.shared.teams import Identity

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
HOLD_S = 600  # a hold left behind by a crashed gateway disappears after this
COUNTER_TTL_S = 40 * 24 * 3600
NO_LIMIT = -1
REDIS_PAUSE_S = 5  # after a failure, how long requests skip Redis instead of waiting on it

# Checking and holding must be one atomic step, hence a script.
_ADMIT = """
local rpm_key, spend_key, holds_key = KEYS[1], KEYS[2], KEYS[3]
local rpm, max_inr, max_tokens = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
local id, hold_inr, hold_tokens, hold_ms = ARGV[4], ARGV[5], ARGV[6], tonumber(ARGV[7])
local time = redis.call('TIME')
local now = time[1] * 1000 + math.floor(time[2] / 1000)

if redis.call('EXISTS', spend_key) == 0 then return {'unseeded', 0} end

local member = id .. ':' .. hold_inr .. ':' .. hold_tokens
if redis.call('ZSCORE', holds_key, member) then return {'ok', 0} end

if rpm >= 0 then
  redis.call('ZREMRANGEBYSCORE', rpm_key, '-inf', now - 60000)
  if redis.call('ZCARD', rpm_key) >= rpm then
    local oldest = redis.call('ZRANGE', rpm_key, 0, 0, 'WITHSCORES')
    return {'rpm', oldest[2] and (oldest[2] + 60000 - now) or 60000}
  end
end

for _, old in ipairs(redis.call('ZRANGEBYSCORE', holds_key, '-inf', now)) do
  local inr, tokens = old:match(':(%d+):(%d+)$')
  redis.call('HINCRBY', spend_key, 'held_inr', '-' .. inr)
  redis.call('HINCRBY', spend_key, 'held_tokens', '-' .. tokens)
  redis.call('ZREM', holds_key, old)
end

local v = redis.call('HMGET', spend_key, 'inr', 'held_inr', 'tokens', 'held_tokens')
for i = 1, 4 do v[i] = tonumber(v[i] or 0) end
if max_inr >= 0 and v[1] + v[2] >= max_inr then
  return {'inr', v[1] >= max_inr and 1 or 0}
end
if max_tokens >= 0 and v[3] + v[4] >= max_tokens then
  return {'tokens', v[3] >= max_tokens and 1 or 0}
end

if rpm >= 0 then
  redis.call('ZADD', rpm_key, now, id)
  redis.call('PEXPIRE', rpm_key, 60000)
end
redis.call('ZADD', holds_key, now + hold_ms, member)
redis.call('EXPIRE', holds_key, redis.call('TTL', spend_key))
redis.call('HINCRBY', spend_key, 'held_inr', hold_inr)
redis.call('HINCRBY', spend_key, 'held_tokens', hold_tokens)
return {'ok', 0}
"""

_SETTLE = """
local spend_key, holds_key = KEYS[1], KEYS[2]
-- If the counters vanished, they will be rebuilt from Postgres. Adding to nothing
-- here would leave a total that looks complete but is not.
if redis.call('EXISTS', spend_key) == 0 then return 0 end
if redis.call('ZREM', holds_key, ARGV[1] .. ':' .. ARGV[2] .. ':' .. ARGV[3]) == 1 then
  redis.call('HINCRBY', spend_key, 'held_inr', '-' .. ARGV[2])
  redis.call('HINCRBY', spend_key, 'held_tokens', '-' .. ARGV[3])
end
redis.call('HINCRBY', spend_key, 'inr', ARGV[4])
redis.call('HINCRBY', spend_key, 'tokens', ARGV[5])
return 1
"""


@dataclass(frozen=True)
class Hold:
    request_id: str
    team_id: UUID
    month: str
    micro_inr: int
    tokens: int


def current_month() -> str:
    return datetime.now(IST).strftime("%Y-%m")


class Limiter:
    def __init__(self, redis: Redis, pool: asyncpg.Pool):
        self._redis = redis
        self._pool = pool
        self._paused_until = 0.0
        self._admit = redis.register_script(_ADMIT)
        self._settle = redis.register_script(_SETTLE)

    async def admit(
        self, who: Identity, request_id: str, micro_inr: int, tokens: int
    ) -> Hold | None:
        """Raises if the caller is over a limit. None means Redis is down: we let the
        request through, because an outage hurts teams more than brief overspending."""
        if time.monotonic() < self._paused_until:
            return None
        hold = Hold(request_id, who.team_id, current_month(), micro_inr, tokens)
        spend_key, holds_key = _keys(hold)
        keys = [f"rpm:{who.key_id}", spend_key, holds_key]
        max_inr = NO_LIMIT if who.budget_inr is None else int(who.budget_inr * 1_000_000)
        args = [
            NO_LIMIT if who.rpm is None else who.rpm, max_inr,
            NO_LIMIT if who.budget_tokens is None else who.budget_tokens,
            request_id, micro_inr, tokens, HOLD_S * 1000,
        ]
        try:
            verdict, detail = await self._admit(keys, args)
            if verdict == "unseeded":
                await self._seed(hold)
                verdict, detail = await self._admit(keys, args)
        except (RedisError, *DB_ERRORS) as exc:
            self._paused_until = time.monotonic() + REDIS_PAUSE_S
            logger.error("LIMITS NOT ENFORCED for %ds team=%s error=%s",
                         REDIS_PAUSE_S, who.team_id, type(exc).__name__)
            return None
        if verdict != "ok":
            self._refuse(who, verdict, int(detail))
        return hold

    async def settle(self, hold: Hold, micro_inr: int, tokens: int) -> None:
        spend_key, holds_key = _keys(hold)
        try:
            await self._settle(
                [spend_key, holds_key],
                [hold.request_id, hold.micro_inr, hold.tokens, micro_inr, tokens],
            )
        except RedisError as exc:
            logger.error("SPEND NOT COUNTED team=%s micro_inr=%d tokens=%d error=%s",
                         hold.team_id, micro_inr, tokens, type(exc).__name__)

    async def _seed(self, hold: Hold) -> None:
        """Start this month's counters from the traces: zero, unless Redis lost its data."""
        row = await self._pool.fetchrow(
            """SELECT coalesce(sum(cost_inr), 0) AS inr, coalesce(sum(total_tokens), 0) AS tokens
               FROM traces WHERE team_id = $1 AND month = $2""",
            hold.team_id, hold.month,
        )
        key, _ = _keys(hold)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hsetnx(key, "inr", int(row["inr"] * 1_000_000))
            pipe.hsetnx(key, "tokens", int(row["tokens"]))
            pipe.expire(key, COUNTER_TTL_S)
            await pipe.execute()

    @staticmethod
    def _refuse(who: Identity, verdict: str, detail: int) -> None:
        logger.warning("refused team=%s key=%s limit=%s", who.team_id, who.key_id, verdict)
        if verdict == "rpm":
            wait = max(1, math.ceil(detail / 1000))
            raise RateLimitExceeded(
                f"This key is limited to {who.rpm} requests per minute. Try again in {wait}s.",
                {"Retry-After": str(wait)},
            )
        limit = f"₹{who.budget_inr:f}" if verdict == "inr" else f"{who.budget_tokens} tokens"
        if detail:  # really spent, so OpenAI clients are told that retrying is pointless
            raise BudgetExceeded(
                f"Team '{who.team}' has used its monthly budget of {limit}.",
                {"x-should-retry": "false"},
            )
        raise BudgetExceeded(
            f"The rest of team '{who.team}'s monthly budget of {limit} is reserved by "
            "requests still in progress. Try again shortly.",
            {"Retry-After": "2"},
        )


def _keys(hold: Hold) -> tuple[str, str]:
    base = f"spend:{hold.team_id}:{hold.month}"
    return base, f"{base}:holds"
