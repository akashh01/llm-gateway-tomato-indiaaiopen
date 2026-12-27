"""The prompt registry: named prompts with numbered versions, one of which is live."""

import re
from uuid import UUID

import asyncpg

_BLANK = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def variables_of(template: str) -> list[str]:
    """The names in {{ }}, each once, in order."""
    return list(dict.fromkeys(_BLANK.findall(template)))


def fill(template: str, variables: dict[str, object]) -> str:
    """One pass, so a value that contains {{ }} itself is left as it is."""
    return _BLANK.sub(lambda match: str(variables[match[1]]), template)


async def find_version(
    db: asyncpg.Pool | asyncpg.Connection, team_id: UUID, name: str, version: int | None
) -> asyncpg.Record | None:
    """The given version, or the live one."""
    return await db.fetchrow(
        """SELECT v.version, v.template
           FROM prompts p JOIN prompt_versions v ON v.prompt_id = p.id
           WHERE p.team_id = $1 AND p.name = $2 AND v.version = coalesce($3, p.live_version)""",
        team_id, name, version,
    )


async def create(
    db: asyncpg.Connection, team_id: UUID, name: str, template: str, created_by: str
) -> UUID:
    """Version 1 is live at once. Raises UniqueViolationError if the team has this name."""
    prompt_id = await db.fetchval(
        "INSERT INTO prompts (team_id, name) VALUES ($1, $2) RETURNING id", team_id, name)
    await add_version(db, prompt_id, template, created_by)
    return prompt_id


async def add_version(
    db: asyncpg.Connection, prompt_id: UUID, template: str, created_by: str
) -> int:
    """Needs a transaction: the lock keeps two people from getting the same number."""
    await db.execute("SELECT FROM prompts WHERE id = $1 FOR UPDATE", prompt_id)
    return await db.fetchval(
        """INSERT INTO prompt_versions (prompt_id, version, template, created_by)
           SELECT $1, coalesce(max(version), 0) + 1, $2, $3
           FROM prompt_versions WHERE prompt_id = $1 RETURNING version""",
        prompt_id, template, created_by,
    )
