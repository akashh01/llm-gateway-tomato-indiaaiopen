"""Fills in a prompt from the registry, for requests that name one:

    {"model": "auto", "messages": [...], "prompt": {"name": "refund", "variables": {...}}}

The prompt becomes the first system message.
"""

import logging
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import asyncpg

from tomato.gateway.auth import DB_ERRORS
from tomato.gateway.errors import InvalidPrompt, ServiceUnavailable
from tomato.gateway.schemas import PromptRef
from tomato.shared.prompts import fill, find_version, variables_of

logger = logging.getLogger(__name__)

CACHE_S = 10  # how long after a promotion the old version can still be served
MAX_CACHED = 10_000


@dataclass(frozen=True)
class FilledPrompt:
    name: str
    version: int
    text: str
    values: str  # what the caller filled in, for the blocked-topics check


class PromptStore:
    def __init__(self, pool: asyncpg.Pool):
        self._pool = pool
        self._cache: dict[tuple, tuple[float, int, str]] = {}

    async def fill(self, team_id: UUID, wanted: PromptRef) -> FilledPrompt:
        version, template = await self._find(team_id, wanted)
        needed = variables_of(template)
        if missing := [name for name in needed if name not in wanted.variables]:
            raise InvalidPrompt(
                f"Prompt '{wanted.name}' version {version} needs variables: {', '.join(missing)}")
        values = "\n".join(str(wanted.variables[name]) for name in needed)
        return FilledPrompt(wanted.name, version, fill(template, wanted.variables), values)

    async def _find(self, team_id: UUID, wanted: PromptRef) -> tuple[int, str]:
        key = (team_id, wanted.name, wanted.version)
        cached = self._cache.get(key)
        if cached and time.monotonic() < cached[0]:
            return cached[1:]
        try:
            row = await find_version(self._pool, *key)
        except DB_ERRORS as exc:
            logger.error("cannot read prompt error=%s using_cached=%s",
                         type(exc).__name__, bool(cached))
            if cached:  # keep known prompts working while Postgres is down
                return cached[1:]
            raise ServiceUnavailable("cannot read prompts right now") from exc
        if row is None:
            self._cache.pop(key, None)
            version = f" version {wanted.version}" if wanted.version else ""
            raise InvalidPrompt(f"Your team has no prompt '{wanted.name}'{version}")
        if len(self._cache) >= MAX_CACHED:
            self._cache.clear()
        self._cache[key] = (time.monotonic() + CACHE_S, row["version"], row["template"])
        return row["version"], row["template"]


def with_prompt(payload: dict[str, Any], prompt: FilledPrompt) -> dict[str, Any]:
    system = {"role": "system", "content": prompt.text}
    return payload | {"messages": [system, *payload["messages"]]}
