"""Teams and their API keys, as stored in Postgres."""

import hashlib
import secrets
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from uuid import UUID

import asyncpg

Policy = Literal["cheapest", "fastest", "best"]


@dataclass(frozen=True)
class Identity:
    """Who is calling, and what they are allowed."""

    key_id: UUID
    team_id: UUID
    team: str
    policy: Policy
    rpm: int | None
    budget_inr: Decimal | None
    budget_tokens: int | None
    blocked_topics: tuple[str, ...]
    cache_enabled: bool
    cache_threshold: float
    cache_ttl_s: int


def hash_key(api_key: str) -> str:
    # A plain hash is enough: keys are 256 random bits, so they cannot be guessed
    # from the hash the way passwords can.
    return hashlib.sha256(api_key.encode()).hexdigest()


async def find_identity(pool: asyncpg.Pool, key_hash: str) -> Identity | None:
    row = await pool.fetchrow(
        """SELECT k.id AS key_id, t.id AS team_id, t.name AS team, t.policy, k.rpm,
                  t.budget_inr, t.budget_tokens, t.blocked_topics, t.cache_enabled,
                  t.cache_threshold, t.cache_ttl_s
           FROM api_keys k JOIN teams t ON t.id = k.team_id
           WHERE k.key_hash = $1 AND k.revoked_at IS NULL""",
        key_hash,
    )
    if row is None:
        return None
    return Identity(**dict(row) | {"blocked_topics": tuple(row["blocked_topics"])})


async def create_team(
    db: asyncpg.Pool | asyncpg.Connection,
    name: str,
    policy: Policy = "cheapest",
    budget_inr: Decimal | None = None,
    budget_tokens: int | None = None,
    blocked_topics: list[str] | None = None,
    cache_enabled: bool = True,
    cache_threshold: float = 0.78,
    cache_ttl_s: int = 3600,
    created_by: Literal["admin", "judge", "eval", "system"] = "admin",
) -> asyncpg.Record:
    return await db.fetchrow(
        """INSERT INTO teams (name, policy, budget_inr, budget_tokens, blocked_topics,
                              cache_enabled, cache_threshold, cache_ttl_s, created_by)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING *""",
        name, policy, budget_inr, budget_tokens, blocked_topics or [],
        cache_enabled, cache_threshold, cache_ttl_s, created_by,
    )


async def create_key(
    db: asyncpg.Pool | asyncpg.Connection, team_id: UUID, rpm: int | None = None
) -> tuple[UUID, str]:
    """Returns the key's id and the key itself, which cannot be read again later."""
    api_key = f"tomato-{secrets.token_urlsafe(32)}"
    key_id = await db.fetchval(
        "INSERT INTO api_keys (team_id, key_hash, hint, rpm) VALUES ($1, $2, $3, $4) RETURNING id",
        team_id, hash_key(api_key), api_key[-4:], rpm,
    )
    return key_id, api_key


async def renew_key(
    db: asyncpg.Pool | asyncpg.Connection, team_id: UUID, label: str, rpm: int | None = None
) -> str:
    """A key for the platform's own use. Keys cannot be read back, so whoever needs one makes
    a new one, which replaces the last key with this label."""
    api_key = f"tomato-{secrets.token_urlsafe(32)}"
    await db.execute(
        """INSERT INTO api_keys (team_id, key_hash, hint, rpm, label) VALUES ($1, $2, $3, $4, $5)
           ON CONFLICT (team_id, label) DO UPDATE
           SET key_hash = excluded.key_hash, hint = excluded.hint, revoked_at = NULL""",
        team_id, hash_key(api_key), api_key[-4:], rpm, label,
    )
    return api_key


async def revoke_label(db: asyncpg.Pool | asyncpg.Connection, team_id: UUID, label: str) -> None:
    await db.execute(
        "UPDATE api_keys SET revoked_at = now() WHERE team_id = $1 AND label = $2", team_id, label)
