"""What the dashboard shows, all computed from the traces table.

error     our side failed: a 5xx, or a stream that broke off
refused   a 4xx: over a limit, a blocked topic, or an invalid request
"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Query, Request

from tomato.control.auth import current_role

router = APIRouter(prefix="/admin", dependencies=[Depends(current_role)])

_ERROR = "(r.status >= 500 OR r.outcome LIKE 'stream\\_%')"
_REFUSED = "(r.status BETWEEN 400 AND 499)"
# Cache hits take milliseconds, and would make the providers look faster than they are.
_TIMED = "(r.outcome = 'ok' AND r.cache IS DISTINCT FROM 'hit')"

_NUMBERS = f"""
    count(*) AS requests,
    count(*) FILTER (WHERE {_ERROR}) AS errors,
    count(*) FILTER (WHERE {_REFUSED}) AS refused,
    -- Refused requests never ran, so they cannot have failed either.
    count(*) FILTER (WHERE {_ERROR})::float
        / nullif(count(*) FILTER (WHERE NOT {_REFUSED}), 0) AS error_rate,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY r.latency_ms) FILTER (WHERE {_TIMED}) AS p50_ms,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY r.latency_ms) FILTER (WHERE {_TIMED}) AS p95_ms,
    coalesce(sum(r.total_tokens), 0)::bigint AS tokens,
    coalesce(sum(r.cost_inr), 0)::float AS cost_inr,
    count(*) FILTER (WHERE r.fallback)::int AS fallbacks,
    count(*) FILTER (WHERE r.cache = 'hit') AS cache_hits,
    count(*) FILTER (WHERE r.cache = 'miss') AS cache_misses,
    count(*) FILTER (WHERE r.cache = 'hit')::float
        / nullif(count(*) FILTER (WHERE r.cache IN ('hit', 'miss')), 0) AS cache_hit_rate"""

Hours = Annotated[int, Query(ge=1, le=8760)]


@router.get("/stats")
async def stats(request: Request, hours: Hours = 24) -> dict:
    """Totals, and the same numbers for the 100 teams that spent the most."""
    pool: asyncpg.Pool = request.app.state.pool
    since = "r.created_at > now() - make_interval(hours => $1)"
    total = await pool.fetchrow(f"SELECT {_NUMBERS} FROM traces r WHERE {since}", hours)
    teams = await pool.fetch(
        f"""SELECT r.team_id, t.name AS team, {_NUMBERS}
            FROM traces r LEFT JOIN teams t ON t.id = r.team_id
            WHERE {since} GROUP BY r.team_id, t.name
            ORDER BY cost_inr DESC, requests DESC LIMIT 100""", hours)
    return {"total": dict(total), "teams": [dict(row) for row in teams]}


@router.get("/traces")
async def list_traces(
    request: Request,
    team_id: UUID | None = None,
    show: Literal["all", "errors", "refused", "fallbacks", "cache_hits"] = "all",
    before: datetime | None = None,
    before_id: str = "",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[dict]:
    """Newest first. For the next page, send the last row's created_at and request_id."""
    only = {"all": "true", "errors": _ERROR, "refused": _REFUSED, "fallbacks": "r.fallback",
            "cache_hits": "r.cache = 'hit'"}[show]
    rows = await request.app.state.pool.fetch(
        f"""SELECT r.request_id, r.created_at, r.team_id, t.name AS team, r.requested_model,
                   r.policy, r.provider, r.model, r.stream, r.status, r.outcome, r.fallback,
                   r.attempts, r.prompt_tokens, r.completion_tokens, r.total_tokens,
                   r.cost_inr::float AS cost_inr, r.usage_estimated, r.first_token_ms,
                   r.latency_ms, r.redactions, r.output_repaired, r.cache, r.cache_similarity
            FROM traces r LEFT JOIN teams t ON t.id = r.team_id
            WHERE {only} AND ($1::uuid IS NULL OR r.team_id = $1)
              AND ($2::timestamptz IS NULL OR (r.created_at, r.request_id) < ($2, $3))
            ORDER BY r.created_at DESC, r.request_id DESC LIMIT $4""",
        team_id, before, before_id, limit,
    )
    return [dict(row) for row in rows]
