"""Datasets, and runs that compare prompt versions and models. The eval worker does the work."""

from typing import Annotated
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from tomato.control.access import Pool, check_team, found
from tomato.control.auth import CurrentUser, current_user
from tomato.control.prompts import Name
from tomato.gateway.catalog import MODELS

router = APIRouter(prefix="/admin", dependencies=[Depends(current_user)])

MAX_WAITING = 3  # unfinished runs per team


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")

    variables: dict[str, str | int | float | bool] = {}
    input: str = Field(min_length=1, max_length=5000)  # the user's message
    expected: str = Field(min_length=1, max_length=500)


Cases = Annotated[list[Case], Field(min_length=1, max_length=50)]


class CasesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cases: Cases


class DatasetIn(CasesIn):
    name: Name


class RunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str
    versions: list[int] = Field(min_length=1, max_length=2)
    models: list[str] = Field(min_length=1, max_length=2)
    dataset_id: UUID


@router.get("/models")
async def list_models(request: Request) -> list[dict]:
    settings = request.app.state.settings
    return [{"name": model.name, "provider": model.provider,
             "ready": bool(getattr(settings, f"{model.provider}_api_key").get_secret_value())}
            for model in MODELS.values()]


@router.get("/datasets")
async def list_datasets(pool: Pool, user: CurrentUser) -> list[dict]:
    rows = await pool.fetch(
        """SELECT d.*, t.name AS team FROM datasets d JOIN teams t ON t.id = d.team_id
           WHERE $1::uuid IS NULL OR d.team_id = $1
           ORDER BY d.created_at DESC LIMIT 500""", user.team_id)
    return [dict(row) for row in rows]


@router.post("/teams/{team_id}/datasets", status_code=201)
async def create_dataset(team_id: UUID, body: DatasetIn, pool: Pool, user: CurrentUser) -> dict:
    check_team(user, team_id)
    try:
        return dict(await pool.fetchrow(
            "INSERT INTO datasets (team_id, name, cases) VALUES ($1, $2, $3) RETURNING *",
            team_id, body.name, body.model_dump()["cases"]))
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, f"This team already has a dataset called '{body.name}'") from None
    except asyncpg.ForeignKeyViolationError:
        raise HTTPException(404, "Not found") from None


@router.put("/datasets/{dataset_id}")
async def replace_cases(dataset_id: UUID, body: CasesIn, pool: Pool, user: CurrentUser) -> dict:
    check_team(user, await pool.fetchval(
        "SELECT team_id FROM datasets WHERE id = $1", dataset_id))
    return dict(found(await pool.fetchrow(
        "UPDATE datasets SET cases = $2 WHERE id = $1 RETURNING *",
        dataset_id, body.model_dump()["cases"])))


@router.post("/teams/{team_id}/evals", status_code=201)
async def start_run(
    team_id: UUID, body: RunIn, pool: Pool, user: CurrentUser, request: Request
) -> dict:
    check_team(user, team_id)
    ready = {model["name"] for model in await list_models(request) if model["ready"]}
    if unknown := set(body.models) - ready:
        raise HTTPException(400, f"No provider key for: {', '.join(sorted(unknown))}")
    versions = await pool.fetchval(
        """SELECT count(*) FROM prompts p JOIN prompt_versions v ON v.prompt_id = p.id
           WHERE p.team_id = $1 AND p.name = $2 AND v.version = ANY($3::int[])""",
        team_id, body.prompt, body.versions)
    if versions != len(set(body.versions)):
        raise HTTPException(400, "This team has no such prompt version")
    row = await pool.fetchrow(
        """INSERT INTO eval_runs (team_id, prompt, versions, models, dataset, cases)
           SELECT $1, $2, $3, $4, d.name, d.cases FROM datasets d
           WHERE d.id = $5 AND d.team_id = $1
             AND (SELECT count(*) FROM eval_runs
                  WHERE team_id = $1 AND status IN ('queued', 'running')) < $6
           RETURNING id""",
        team_id, body.prompt, sorted(set(body.versions)), sorted(set(body.models)),
        body.dataset_id, MAX_WAITING)
    if row is None:
        raise HTTPException(409, "No such dataset in this team, or it already has "
                                 f"{MAX_WAITING} unfinished runs")
    return dict(row)


_SUMMARY = """
    SELECT e.run_id, e.version, e.model, count(*)::int AS answered,
           count(*) FILTER (WHERE e.correct)::int AS correct,
           count(*) FILTER (WHERE e.correct IS NULL)::int AS failed,
           -- Of the cases that got an answer. Failed calls are shown apart.
           count(*) FILTER (WHERE e.correct)::float / nullif(count(e.correct), 0) AS accuracy,
           avg(r.latency_ms) FILTER (WHERE e.correct IS NOT NULL)::float AS latency_ms,
           coalesce(sum(r.cost_inr), 0)::float AS cost_inr
    FROM eval_results e LEFT JOIN traces r ON r.request_id = e.request_id
    WHERE e.run_id = ANY($1::uuid[]) GROUP BY e.run_id, e.version, e.model
    ORDER BY e.model, e.version"""

_RUN = """SELECT e.id, e.team_id, t.name AS team, e.prompt, e.versions, e.models, e.dataset,
                 e.status, e.error, e.created_at, e.finished_at,
                 jsonb_array_length(e.cases) AS cases
          FROM eval_runs e JOIN teams t ON t.id = e.team_id"""


@router.get("/evals")
async def list_runs(pool: Pool, user: CurrentUser) -> list[dict]:
    runs = await pool.fetch(f"""{_RUN} WHERE $1::uuid IS NULL OR e.team_id = $1
            ORDER BY e.created_at DESC LIMIT 50""", user.team_id)
    summary = await pool.fetch(_SUMMARY, [run["id"] for run in runs])
    return [dict(run) | {"summary": [dict(s) for s in summary if s["run_id"] == run["id"]]}
            for run in runs]


@router.get("/evals/{run_id}")
async def show_run(run_id: UUID, pool: Pool, user: CurrentUser) -> dict:
    run = found(await pool.fetchrow(f"{_RUN} WHERE e.id = $1", run_id))
    check_team(user, run["team_id"])
    results = await pool.fetch(
        """SELECT e.version, e.model, e.case_no, c.value ->> 'input' AS input,
                  c.value -> 'variables' AS variables, c.value ->> 'expected' AS expected,
                  e.answer, e.correct, e.error, r.latency_ms, r.cost_inr::float AS cost_inr
           FROM eval_results e JOIN eval_runs run ON run.id = e.run_id
           CROSS JOIN LATERAL jsonb_array_elements(run.cases) WITH ORDINALITY AS c (value, n)
           LEFT JOIN traces r ON r.request_id = e.request_id
           WHERE e.run_id = $1 AND c.n = e.case_no + 1
           ORDER BY e.case_no, e.model, e.version""", run_id)
    return dict(run) | {"summary": [dict(s) for s in await pool.fetch(_SUMMARY, [run_id])],
                        "results": [dict(row) for row in results]}
