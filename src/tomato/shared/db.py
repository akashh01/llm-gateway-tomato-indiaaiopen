import json
from importlib.resources import files

import asyncpg

_SCHEMA_LOCK = 7305  # any fixed number; stops two services applying the schema at once


async def connect(database_url: str, pool_size: int) -> asyncpg.Pool:
    """Open a pool and make sure the tables exist."""
    pool = await asyncpg.create_pool(
        database_url, min_size=1, max_size=pool_size, command_timeout=10, init=_setup_connection
    )
    async with pool.acquire() as connection, connection.transaction():
        await connection.execute("SELECT pg_advisory_xact_lock($1)", _SCHEMA_LOCK)
        await connection.execute(files("tomato.shared").joinpath("schema.sql").read_text("utf-8"))
    return pool


async def _setup_connection(connection: asyncpg.Connection) -> None:
    await connection.set_type_codec(
        "jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads
    )
