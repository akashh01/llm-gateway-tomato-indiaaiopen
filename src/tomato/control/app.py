"""Control plane: manage teams, keys, budgets and policies, and serve the admin UI.

Runs as its own service. If it is down, the gateway keeps serving.
"""

import logging
from contextlib import asynccontextmanager, nullcontext
from decimal import Decimal
from typing import Annotated
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from tomato.agent import app as agent
from tomato.control import auth, evals, mcp, observability, prompts
from tomato.control.access import Pool, admin_only, check_team, found, support_only
from tomato.control.auth import ADMIN, Accounts, CurrentUser, User, current_user
from tomato.shared import db, demo, teams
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


router = APIRouter(prefix="/admin", dependencies=[Depends(current_user)])


@router.post("/teams", status_code=201, dependencies=[Depends(admin_only)])
async def create_team(body: TeamIn, pool: Pool) -> dict:
    return dict(await teams.create_team(pool, **body.model_dump(), created_by=ADMIN))


@router.get("/teams")
async def list_teams(
    pool: Pool, user: CurrentUser, search: str = "",
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> list[dict]:
    """Newest first, with what each has used of this month's budget."""
    rows = await pool.fetch(
        """SELECT t.*, used.*
           FROM (SELECT * FROM teams WHERE strpos(lower(name), lower($1)) > 0
                   AND ($3::uuid IS NULL OR id = $3)
                 ORDER BY created_at DESC LIMIT $2) t
           CROSS JOIN LATERAL (
               SELECT coalesce(sum(cost_inr), 0) AS spent_inr,
                      coalesce(sum(total_tokens), 0)::bigint AS spent_tokens
               FROM traces
               WHERE team_id = t.id
                 AND month = to_char(now() AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM')
           ) used ORDER BY t.created_at DESC""",
        search, limit, user.team_id,
    )
    return [dict(row) for row in rows]


# Teams may not change their own row: a limit that you can raise yourself is not a limit.
@router.patch("/teams/{team_id}", dependencies=[Depends(admin_only)])
async def update_team(team_id: UUID, body: TeamPatch, pool: Pool) -> dict:
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "Nothing to change")
    # Column names come from TeamPatch's own fields, never from the caller.
    columns = ", ".join(f"{name} = ${i}" for i, name in enumerate(changes, start=2))
    row = await pool.fetchrow(
        f"UPDATE teams SET {columns} WHERE id = $1 RETURNING *", team_id, *changes.values()
    )
    return dict(found(row))


@router.get("/teams/{team_id}/usage")
async def team_usage(team_id: UUID, pool: Pool, user: CurrentUser) -> list[dict]:
    """Totals per month, newest first."""
    check_team(user, team_id)
    rows = await pool.fetch(
        """SELECT month, count(*) AS requests, sum(prompt_tokens) AS prompt_tokens,
                  sum(completion_tokens) AS completion_tokens, sum(total_tokens) AS total_tokens,
                  sum(cost_inr) AS cost_inr
           FROM traces WHERE team_id = $1 GROUP BY month ORDER BY month DESC""",
        team_id,
    )
    return [dict(row) for row in rows]


@router.get("/cache")
async def cache_hit_rates(
    pool: Pool, user: CurrentUser, hours: Annotated[int, Query(ge=1, le=8760)] = 24
) -> list[dict]:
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
             AND ($2::uuid IS NULL OR r.team_id = $2)
           GROUP BY r.team_id, t.name ORDER BY hits DESC""",
        hours, user.team_id,
    )
    return [dict(row) for row in rows]


@router.post("/teams/{team_id}/keys", status_code=201)
async def create_key(team_id: UUID, body: KeyIn, pool: Pool, user: CurrentUser) -> dict:
    check_team(user, team_id)
    try:
        key_id, api_key = await teams.create_key(pool, team_id, body.rpm)
    except asyncpg.ForeignKeyViolationError:
        raise HTTPException(404, "Not found") from None
    return {"id": key_id, "api_key": api_key, "rpm": body.rpm}


@router.get("/teams/{team_id}/keys")
async def list_keys(team_id: UUID, pool: Pool, user: CurrentUser) -> list[dict]:
    check_team(user, team_id)
    rows = await pool.fetch(
        """SELECT id, hint, rpm, label, created_at, revoked_at FROM api_keys
           WHERE team_id = $1 ORDER BY created_at""",
        team_id,
    )
    return [dict(row) for row in rows]


@router.patch("/keys/{key_id}")
async def update_key(key_id: UUID, body: KeyIn, pool: Pool, user: CurrentUser) -> dict:
    await _check_key(user, pool, key_id)
    row = await pool.fetchrow(
        "UPDATE api_keys SET rpm = $2 WHERE id = $1 RETURNING id, hint, rpm, revoked_at",
        key_id, body.rpm,
    )
    return dict(found(row))


@router.delete("/keys/{key_id}")
async def revoke_key(key_id: UUID, pool: Pool, user: CurrentUser) -> dict:
    await _check_key(user, pool, key_id)
    row = await pool.fetchrow(
        """UPDATE api_keys SET revoked_at = coalesce(revoked_at, now()) WHERE id = $1
           RETURNING id, hint, rpm, revoked_at""",
        key_id,
    )
    return dict(found(row))


async def _check_key(user: User, pool: asyncpg.Pool, key_id: UUID) -> None:
    key = found(await pool.fetchrow("SELECT team_id, label FROM api_keys WHERE id = $1", key_id))
    check_team(user, key["team_id"])
    if key["label"] and not user.is_admin:
        raise HTTPException(403, f"The platform made this key for the {key['label']}. "
                                 "Only the admin can change it.")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.log_level)
    token = settings.mcp_token.get_secret_value()
    mcp_server = mcp.ReadOnlyMcp(token, lambda: app.state.pool) if token else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.pool = await db.connect(settings.database_url, settings.db_pool_size)
        demo_teams = await demo.seed(app.state.pool)
        app.state.accounts = Accounts(settings, demo_teams)
        app.state.agent = await agent.start(settings, app.state.pool, demo_teams["support"])
        async with mcp_server.running() if mcp_server else nullcontext():
            yield
        await app.state.agent.close()
        await app.state.pool.close()

    app = FastAPI(title="Tomato AI Control Plane", lifespan=lifespan)
    app.add_middleware(RequestLogMiddleware)
    app.include_router(auth.router)
    app.include_router(observability.router)
    app.include_router(router)
    app.include_router(prompts.router)
    app.include_router(evals.router)
    app.include_router(agent.router, prefix="/admin/agent", dependencies=[Depends(support_only)])

    @app.middleware("http")
    async def protect_pages(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path not in ("/docs", "/redoc"):  # these load scripts from a CDN
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; frame-ancestors 'none'")
        return response

    if mcp_server:
        app.add_route(mcp.PATH, mcp_server, include_in_schema=False)

    # Last, because it answers every path that nothing above has claimed.
    if settings.ui_dir.is_dir():
        app.mount("/", StaticFiles(directory=settings.ui_dir, html=True))
    else:
        logger.warning("admin UI not built: run npm install and npm run build in admin-ui")
    return app
