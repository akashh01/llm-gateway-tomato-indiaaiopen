"""The prompt registry's admin API. A saved version never changes; promoting picks the live one."""

from typing import Annotated
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from tomato.control.access import Pool, check_team, found
from tomato.control.auth import CurrentUser, User, current_user
from tomato.shared import prompts

router = APIRouter(prefix="/admin", dependencies=[Depends(current_user)])

Name = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
Template = Annotated[str, Field(min_length=1, max_length=20_000)]


class VersionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template: Template


class PromptIn(VersionIn):
    name: Name


class Promotion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int


@router.get("/prompts")
async def list_prompts(pool: Pool, user: CurrentUser) -> list[dict]:
    rows = await pool.fetch(
        """SELECT p.id, p.team_id, t.name AS team, p.name, p.live_version, p.live_since,
                  (SELECT max(version) FROM prompt_versions
                   WHERE prompt_id = p.id) AS latest_version
           FROM prompts p JOIN teams t ON t.id = p.team_id
           WHERE $1::uuid IS NULL OR p.team_id = $1
           ORDER BY p.created_at DESC LIMIT 500""", user.team_id)
    return [dict(row) for row in rows]


@router.post("/teams/{team_id}/prompts", status_code=201)
async def create_prompt(team_id: UUID, body: PromptIn, pool: Pool, user: CurrentUser) -> dict:
    check_team(user, team_id)
    try:
        async with pool.acquire() as connection, connection.transaction():
            prompt_id = await prompts.create(
                connection, team_id, body.name, body.template, user.name)
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, f"This team already has a prompt called '{body.name}'") from None
    except asyncpg.ForeignKeyViolationError:
        raise HTTPException(404, "Not found") from None
    return {"id": prompt_id, "version": 1}


@router.get("/prompts/{prompt_id}/versions")
async def list_versions(prompt_id: UUID, pool: Pool, user: CurrentUser) -> list[dict]:
    await _check_prompt(user, pool, prompt_id)
    rows = await pool.fetch(
        """SELECT version, template, created_by, created_at FROM prompt_versions
           WHERE prompt_id = $1 ORDER BY version DESC""", prompt_id)
    return [dict(row) | {"variables": prompts.variables_of(row["template"])} for row in rows]


@router.post("/prompts/{prompt_id}/versions", status_code=201)
async def add_version(prompt_id: UUID, body: VersionIn, pool: Pool, user: CurrentUser) -> dict:
    await _check_prompt(user, pool, prompt_id)
    async with pool.acquire() as connection, connection.transaction():
        version = await prompts.add_version(connection, prompt_id, body.template, user.name)
    return {"version": version}


@router.post("/prompts/{prompt_id}/promote")
async def promote(prompt_id: UUID, body: Promotion, pool: Pool, user: CurrentUser) -> dict:
    """The gateway serves the new version within 10 seconds. To go back, promote the old one."""
    await _check_prompt(user, pool, prompt_id)
    row = await pool.fetchrow(
        """UPDATE prompts p SET live_version = v.version, live_since = now()
           FROM prompt_versions v WHERE p.id = $1 AND v.prompt_id = p.id AND v.version = $2
           RETURNING p.id, p.live_version""", prompt_id, body.version)
    return dict(found(row))


async def _check_prompt(user: User, pool: asyncpg.Pool, prompt_id: UUID) -> None:
    check_team(user, await pool.fetchval(
        "SELECT team_id FROM prompts WHERE id = $1", prompt_id))
