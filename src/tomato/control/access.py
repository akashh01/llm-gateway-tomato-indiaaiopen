"""What the admin API's endpoints share: the database, who may change what, and 404s."""

from typing import Annotated
from uuid import UUID

import asyncpg
from fastapi import Depends, HTTPException, Request

from tomato.control.auth import Role


def _pool(request: Request) -> asyncpg.Pool:
    return request.app.state.pool


Pool = Annotated[asyncpg.Pool, Depends(_pool)]


async def may_edit(role: Role, pool: asyncpg.Pool, team_id: UUID | None) -> None:
    """The judge login is public, so it must not be able to break anyone else's team."""
    if role == "admin" or team_id is None:
        return
    owner = await pool.fetchval("SELECT created_by FROM teams WHERE id = $1", team_id)
    if owner not in (None, "judge"):  # None: no such team, which the caller reports as a 404
        raise HTTPException(403, "The judge login can only change teams made with it")


def found(row: asyncpg.Record | None) -> asyncpg.Record:
    if row is None:
        raise HTTPException(404, "Not found")
    return row
