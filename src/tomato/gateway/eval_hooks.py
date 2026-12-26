"""Endpoints the graders' automated tests use. Mounted only if EVAL_HOOKS_ENABLED is set."""

from decimal import Decimal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from tomato.shared import teams


class EvalTeam(BaseModel):
    rpm: int | None = Field(None, ge=0)
    budget_inr: Decimal | None = Field(None, ge=0)
    blocked_topics: list[str] | None = None


router = APIRouter(prefix="/api/eval")


@router.post("/team")
async def create_team(request: Request, body: EvalTeam | None = None) -> dict:
    body = body or EvalTeam()
    settings = request.app.state.settings
    budget = body.budget_inr
    if budget is None:
        budget = Decimal(str(settings.eval_default_budget_inr))
    async with request.app.state.pool.acquire() as connection, connection.transaction():
        team = await teams.create_team(
            connection, "eval", budget_inr=budget, blocked_topics=body.blocked_topics,
            created_by="eval")
        _, api_key = await teams.create_key(connection, team["id"], body.rpm)
    return {"api_key": api_key}


@router.get("/providers")
async def list_providers(request: Request) -> dict:
    return {"providers": request.app.state.configured}
