"""Control plane: manage teams, keys, budgets and policies.

Runs as its own service. If it is down, the gateway keeps serving.
"""

import secrets
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Annotated
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from tomato.shared import db, teams
from tomato.shared.config import Settings
from tomato.shared.logs import RequestLogMiddleware, configure_logging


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
_bearer = HTTPBearer(auto_error=False)


def _require_admin(
    request: Request, sent: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> None:
    expected = request.app.state.admin_token
    if not expected:
        raise HTTPException(503, "Set ADMIN_TOKEN to use the admin API")
    if not sent or not secrets.compare_digest(sent.credentials.encode(), expected.encode()):
        raise HTTPException(401, "Invalid admin token")


router = APIRouter(prefix="/admin", dependencies=[Depends(_require_admin)])


@router.post("/teams", status_code=201)
async def create_team(body: TeamIn, pool: Pool) -> dict:
    return dict(await teams.create_team(pool, **body.model_dump()))


@router.get("/teams")
async def list_teams(pool: Pool) -> list[dict]:
    return [dict(row) for row in await pool.fetch("SELECT * FROM teams ORDER BY created_at")]


@router.patch("/teams/{team_id}")
async def update_team(team_id: UUID, body: TeamPatch, pool: Pool) -> dict:
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "Nothing to change")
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
async def create_key(team_id: UUID, body: KeyIn, pool: Pool) -> dict:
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
async def update_key(key_id: UUID, body: KeyIn, pool: Pool) -> dict:
    row = await pool.fetchrow(
        "UPDATE api_keys SET rpm = $2 WHERE id = $1 RETURNING id, hint, rpm, revoked_at",
        key_id, body.rpm,
    )
    return dict(_found(row))


@router.delete("/keys/{key_id}")
async def revoke_key(key_id: UUID, pool: Pool) -> dict:
    row = await pool.fetchrow(
        """UPDATE api_keys SET revoked_at = coalesce(revoked_at, now()) WHERE id = $1
           RETURNING id, hint, rpm, revoked_at""",
        key_id,
    )
    return dict(_found(row))


def _found(row: asyncpg.Record | None) -> asyncpg.Record:
    if row is None:
        raise HTTPException(404, "Not found")
    return row


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.admin_token = settings.admin_token.get_secret_value()
        app.state.pool = await db.connect(settings.database_url)
        yield
        await app.state.pool.close()

    app = FastAPI(title="Tomato AI Control Plane", lifespan=lifespan)
    app.add_middleware(RequestLogMiddleware)
    app.include_router(router)
    return app
