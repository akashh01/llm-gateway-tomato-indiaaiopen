"""What the dashboard shows, all computed from the traces table.

error     our side failed: a 5xx, or a stream that broke off
refused   a 4xx: over a limit, a blocked topic, or an invalid request
"""

from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Query, Request

from tomato.control.auth import CurrentUser, current_user

router = APIRouter(prefix="/admin", dependencies=[Depends(current_user)])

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

# How wide one bar of the charts is, for periods of up to this many hours.
_BAR_WIDTHS = [(1, timedelta(minutes=5)), (24, timedelta(hours=1)), (168, timedelta(hours=6))]

_SINCE = "r.created_at > now() - make_interval(hours => $1)"

_TIMELINE = f"""
    WITH bars AS (
        SELECT date_bin($2, r.created_at, $3) AS start,
               count(*) FILTER (WHERE {_ERROR}) AS errors,
               count(*) FILTER (WHERE {_REFUSED}) AS refused,
               count(*) FILTER (WHERE r.cache = 'hit' AND NOT {_ERROR}) AS cache_hits,
               count(*) FILTER (WHERE r.cache IS DISTINCT FROM 'hit' AND r.status < 400
                                AND NOT {_ERROR}) AS answered,
               sum(r.cost_inr)::float AS cost_inr
        FROM traces r WHERE {_SINCE} AND ($4::uuid IS NULL OR r.team_id = $4)
        GROUP BY 1)
    SELECT start, coalesce(answered, 0) AS answered, coalesce(cache_hits, 0) AS cache_hits,
           coalesce(refused, 0) AS refused, coalesce(errors, 0) AS errors,
           coalesce(cost_inr, 0) AS cost_inr
    FROM generate_series(date_bin($2, now() - make_interval(hours => $1), $3), now(), $2) start
    LEFT JOIN bars USING (start) ORDER BY start"""
_MIDNIGHT = datetime.fromisoformat("2026-01-01T00:00+05:30")  # so that a day's bar is an Indian day

Hours = Annotated[int, Query(ge=1, le=8760)]


@router.get("/stats")
async def stats(request: Request, user: CurrentUser, hours: Hours = 24) -> dict:
    """Totals, the same numbers for the 100 teams that spent the most, and the charts. Teams
    see only their own."""
    pool: asyncpg.Pool = request.app.state.pool
    of = (hours, user.team_id)
    since = f"{_SINCE} AND ($2::uuid IS NULL OR r.team_id = $2)"
    total = await pool.fetchrow(f"SELECT {_NUMBERS} FROM traces r WHERE {since}", *of)
    teams = await pool.fetch(
        f"""SELECT r.team_id, t.name AS team, {_NUMBERS}
            FROM traces r LEFT JOIN teams t ON t.id = r.team_id
            WHERE {since} GROUP BY r.team_id, t.name
            ORDER BY cost_inr DESC, requests DESC LIMIT 100""", *of)
    width = next((w for most, w in _BAR_WIDTHS if hours <= most), timedelta(days=1))
    timeline = await pool.fetch(_TIMELINE, hours, width, _MIDNIGHT, user.team_id)
    # By the model that answered. A cached answer has no model.
    models = await pool.fetch(
        f"""SELECT r.provider, r.model, count(*) AS requests,
                   sum(r.total_tokens)::bigint AS tokens, sum(r.cost_inr)::float AS cost_inr
            FROM traces r WHERE {since} AND r.model IS NOT NULL
            GROUP BY r.provider, r.model ORDER BY cost_inr DESC, requests DESC""", *of)
    return {"total": dict(total), "teams": [dict(row) for row in teams],
            "timeline": [dict(row) for row in timeline], "models": [dict(row) for row in models]}


@router.get("/traces")
async def list_traces(
    request: Request,
    user: CurrentUser,
    team_id: UUID | None = None,
    run_id: str | None = None,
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
                   r.latency_ms, r.redactions, r.output_repaired, r.cache, r.cache_similarity,
                   r.checks,
                   r.prompt, r.prompt_version, r.run_id
            FROM traces r LEFT JOIN teams t ON t.id = r.team_id
            WHERE {only} AND ($1::uuid IS NULL OR r.team_id = $1)
              AND ($6::uuid IS NULL OR r.team_id = $6)
              AND ($5::text IS NULL OR r.run_id = $5)
              AND ($2::timestamptz IS NULL OR (r.created_at, r.request_id) < ($2, $3))
            ORDER BY r.created_at DESC, r.request_id DESC LIMIT $4""",
        team_id, before, before_id, limit, run_id, user.team_id,
    )
    return [dict(row) for row in rows]
