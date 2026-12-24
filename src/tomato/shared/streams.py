from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

TRACE_STREAM = "traces"


def connect(redis_url: str, timeout_s: float = 1.0) -> Redis:
    """Fails fast, so that a dead Redis costs a request a moment rather than minutes."""
    return Redis(connection_pool=BlockingConnectionPool.from_url(
        redis_url,
        max_connections=50,
        timeout=timeout_s,
        socket_timeout=timeout_s,
        socket_connect_timeout=timeout_s,
        decode_responses=True,
        retry=Retry(NoBackoff(), 1),  # one, for connections that went stale while idle
    ))
