"""Control plane: manage teams, keys, budgets and policies, and serve the admin UI.

Runs as its own service. If it is down, the gateway keeps serving.
"""

import logging
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Annotated
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from tomato.control import auth, observability
from tomato.control.auth import Accounts, CurrentRole, Role, current_role
from tomato.shared import db, teams
from tomato.shared.config import Settings
from tomato.shared.logs import RequestLogMiddleware, configure_logging

logger = logging.getLogger(__name__)


class TeamIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    policy: teams.Policy = "cheapest"
    budget_inr: Decimal | None = Field(None, ge=0)
    budget_tokens: int | None = Field(None, ge=0)
    blocked_topics: list[str] = []
    cache_enabled: bool = True
    cache_threshold: float = Field(0.78, ge=0, le=1)
    cache_ttl_s: int = Field(3600, ge=0)


class TeamPatch(BaseModel):
    """Only the fields sent are changed. Sending null for a budget removes it."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(None, min_length=1, max_length=100)
    policy: teams.Policy = None
    budget_inr: Decimal | None = Field(None, ge=0)
    budget_tokens: int | None = Field(None, ge=0)
    blocked_topics: list[str] = None
    cache_enabled: bool = None
    cache_threshold: float = Field(None, ge=0, le=1)
    cache_ttl_s: int = Field(None, ge=0)


class KeyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rpm: int | None = Field(None, ge=0)


def _pool(request: Request) -> asyncpg.Pool:
    return request.app.state.pool


Pool = Annotated[asyncpg.Pool, Depends(_pool)]
async def _may_edit(role: Role, pool: asyncpg.Pool, team_id: UUID | None) -> None:
    """The judge login is public, so it must not be able to break anyone else's team."""
    if role == "admin" or team_id is None:
        return
    owner = await pool.fetchval("SELECT created_by FROM teams WHERE id = $1", team_id)
    if owner not in (None, "judge"):  # None: no such team, which the caller reports as a 404
        raise HTTPException(403, "The judge login can only change teams made with it")


def _check_judge_budget(role: Role, budget: Decimal | None, request: Request) -> None:
    most = request.app.state.judge_max_budget_inr
    if role == "judge" and (budget is None or budget > most):
        raise HTTPException(403, f"The judge login can set a budget of at most ₹{most:g}")


router = APIRouter(prefix="/admin", dependencies=[Depends(current_role)])


@router.post("/teams", status_code=201)
async def create_team(body: TeamIn, pool: Pool, role: CurrentRole, request: Request) -> dict:
    _check_judge_budget(role, body.budget_inr, request)
    return dict(await teams.create_team(pool, **body.model_dump(), created_by=role))


@router.get("/teams")
async def list_teams(
    pool: Pool, search: str = "", limit: Annotated[int, Query(ge=1, le=500)] = 200
) -> list[dict]:
    """Newest first, with what each has used of this month's budget."""
    rows = await pool.fetch(
        """SELECT t.*, used.*
           FROM (SELECT * FROM teams WHERE strpos(lower(name), lower($1)) > 0
                 ORDER BY created_at DESC LIMIT $2) t
           CROSS JOIN LATERAL (
               SELECT coalesce(sum(cost_inr), 0) AS spent_inr,
                      coalesce(sum(total_tokens), 0)::bigint AS spent_tokens
               FROM traces
               WHERE team_id = t.id
                 AND month = to_char(now() AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM')
           ) used ORDER BY t.created_at DESC""",
        search, limit,
    )
    return [dict(row) for row in rows]


@router.patch("/teams/{team_id}")
async def update_team(
    team_id: UUID, body: TeamPatch, pool: Pool, role: CurrentRole, request: Request
) -> dict:
    await _may_edit(role, pool, team_id)
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "Nothing to change")
    if "budget_inr" in changes:
        _check_judge_budget(role, body.budget_inr, request)
    # Column names come from TeamPatch's own fields, never from the caller.
    columns = ", ".join(f"{name} = ${i}" for i, name in enumerate(changes, start=2))
    row = await pool.fetchrow(
        f"UPDATE teams SET {columns} WHERE id = $1 RETURNING *", team_id, *changes.values()
    )
    return dict(_found(row))


@router.get("/teams/{team_id}/usage")
async def team_usage(team_id: UUID, pool: Pool) -> list[dict]:
    """Totals per month, newest first."""
    rows = await pool.fetch(
        """SELECT month, count(*) AS requests, sum(prompt_tokens) AS prompt_tokens,
                  sum(completion_tokens) AS completion_tokens, sum(total_tokens) AS total_tokens,
                  sum(cost_inr) AS cost_inr
           FROM traces WHERE team_id = $1 GROUP BY month ORDER BY month DESC""",
        team_id,
    )
    return [dict(row) for row in rows]


@router.get("/cache")
async def cache_hit_rates(pool: Pool, hours: Annotated[int, Query(ge=1, le=8760)] = 24) -> list:
    """Per team. Requests that could not use the cache are counted apart, as `bypassed`."""
    rows = await pool.fetch(
        """SELECT r.team_id, t.name AS team,
                  count(*) FILTER (WHERE cache = 'hit') AS hits,
                  count(*) FILTER (WHERE cache = 'miss') AS misses,
                  count(*) FILTER (WHERE cache = 'bypass') AS bypassed,
                  round(count(*) FILTER (WHERE cache = 'hit')::numeric
                        / nullif(count(*) FILTER (WHERE cache IN ('hit', 'miss')), 0), 4)::float
                      AS hit_rate
           FROM traces r LEFT JOIN teams t ON t.id = r.team_id
           WHERE r.created_at > now() - make_interval(hours => $1) AND cache IS NOT NULL
           GROUP BY r.team_id, t.name ORDER BY hits DESC""",
        hours,
    )
    return [dict(row) for row in rows]


@router.post("/teams/{team_id}/keys", status_code=201)
async def create_key(team_id: UUID, body: KeyIn, pool: Pool, role: CurrentRole) -> dict:
    await _may_edit(role, pool, team_id)
    try:
        key_id, api_key = await teams.create_key(pool, team_id, body.rpm)
    except asyncpg.ForeignKeyViolationError:
        raise HTTPException(404, "Not found") from None
    return {"id": key_id, "api_key": api_key, "rpm": body.rpm}


@router.get("/teams/{team_id}/keys")
async def list_keys(team_id: UUID, pool: Pool) -> list[dict]:
    rows = await pool.fetch(
        """SELECT id, hint, rpm, created_at, revoked_at FROM api_keys
           WHERE team_id = $1 ORDER BY created_at""",
        team_id,
    )
    return [dict(row) for row in rows]


@router.patch("/keys/{key_id}")
async def update_key(key_id: UUID, body: KeyIn, pool: Pool, role: CurrentRole) -> dict:
    await _may_edit(role, pool, await _team_of(pool, key_id))
    row = await pool.fetchrow(
        "UPDATE api_keys SET rpm = $2 WHERE id = $1 RETURNING id, hint, rpm, revoked_at",
        key_id, body.rpm,
    )
    return dict(_found(row))


@router.delete("/keys/{key_id}")
async def revoke_key(key_id: UUID, pool: Pool, role: CurrentRole) -> dict:
    await _may_edit(role, pool, await _team_of(pool, key_id))
    row = await pool.fetchrow(
        """UPDATE api_keys SET revoked_at = coalesce(revoked_at, now()) WHERE id = $1
           RETURNING id, hint, rpm, revoked_at""",
        key_id,
    )
    return dict(_found(row))


async def _team_of(pool: asyncpg.Pool, key_id: UUID) -> UUID | None:
    return await pool.fetchval("SELECT team_id FROM api_keys WHERE id = $1", key_id)


def _found(row: asyncpg.Record | None) -> asyncpg.Record:
    if row is None:
        raise HTTPException(404, "Not found")
    return row


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.accounts = Accounts(settings)
        app.state.judge_max_budget_inr = settings.judge_max_budget_inr
        app.state.pool = await db.connect(settings.database_url)
        yield
        await app.state.pool.close()

    app = FastAPI(title="Tomato AI Control Plane", lifespan=lifespan)
    app.add_middleware(RequestLogMiddleware)
    app.include_router(auth.router)
    app.include_router(observability.router)
    app.include_router(router)

    @app.middleware("http")
    async def protect_pages(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path not in ("/docs", "/redoc"):  # these load scripts from a CDN
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; frame-ancestors 'none'")
        return response

    # Last, because it answers every path that nothing above has claimed.
    if settings.ui_dir.is_dir():
        app.mount("/", StaticFiles(directory=settings.ui_dir, html=True))
    else:
        logger.warning("admin UI not built: run npm install and npm run build in admin-ui")
    return app
