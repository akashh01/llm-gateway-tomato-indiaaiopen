import logging
import time

import asyncpg

from tomato.gateway.errors import InvalidApiKey, ServiceUnavailable
from tomato.shared.teams import Identity, find_identity, hash_key

logger = logging.getLogger(__name__)

CACHE_S = 10  # how long a revoked key or an old budget can stay in use
MAX_CACHED = 10_000
DB_ERRORS = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError)


class Authenticator:
    """API key -> team. Remembers answers briefly, so most requests skip Postgres."""

    def __init__(self, pool: asyncpg.Pool):
        self._pool = pool
        self._cache: dict[str, tuple[float, Identity]] = {}

    async def identify(self, authorization: str | None) -> Identity:
        scheme, _, api_key = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not api_key.strip():
            raise InvalidApiKey("Missing API key. Send it as: Authorization: Bearer <key>")
        key_hash = hash_key(api_key.strip())

        expires, cached = self._cache.get(key_hash, (0.0, None))
        if cached and time.monotonic() < expires:
            return cached
        try:
            identity = await find_identity(self._pool, key_hash)
        except DB_ERRORS as exc:
            logger.error("cannot check API key error=%s using_cached=%s",
                         type(exc).__name__, bool(cached))
            if cached:  # keep known teams running while Postgres is down
                return cached
            raise ServiceUnavailable("cannot check API keys right now") from exc
        if identity is None:
            self._cache.pop(key_hash, None)
            raise InvalidApiKey("Invalid API key")
        if len(self._cache) >= MAX_CACHED:
            self._cache.clear()
        self._cache[key_hash] = (time.monotonic() + CACHE_S, identity)
        return identity
