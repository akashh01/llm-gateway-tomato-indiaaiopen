"""What the admin API's endpoints share: the database, whose data a login may touch, and 404s.

Lists take the user's team id: NULL, for the admin, means every team.
"""

from typing import Annotated
from uuid import UUID

import asyncpg
from fastapi import Depends, HTTPException, Request

from tomato.control.auth import CurrentUser, User


def _pool(request: Request) -> asyncpg.Pool:
    return request.app.state.pool


Pool = Annotated[asyncpg.Pool, Depends(_pool)]


def check_team(user: User, team_id: UUID | None) -> None:
    """Another team's things answer like things that do not exist."""
    if team_id is None or not (user.is_admin or user.team_id == team_id):
        raise HTTPException(404, "Not found")


def admin_only(user: CurrentUser) -> None:
    if not user.is_admin:
        raise HTTPException(403, "Only the admin can do this")


def support_only(user: CurrentUser) -> None:
    """The refund agent is Customer Support's app."""
    if not user.is_admin and user.name != "support":
        raise HTTPException(403, "Only Customer Support can use the refund agent")


def found(row: asyncpg.Record | None) -> asyncpg.Record:
    if row is None:
        raise HTTPException(404, "Not found")
    return row
