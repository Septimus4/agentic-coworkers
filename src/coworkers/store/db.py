"""Database access: one async pool, schema applied on start."""

from __future__ import annotations

from importlib import resources

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

Pool = AsyncConnectionPool[AsyncConnection[DictRow]]


async def open_pool(database_url: str, *, max_size: int = 10) -> Pool:
    pool: Pool = AsyncConnectionPool(
        database_url,
        max_size=max_size,
        open=False,
        connection_class=AsyncConnection[DictRow],
        kwargs={"row_factory": dict_row},
    )
    await pool.open()
    return pool


async def apply_schema(pool: Pool) -> None:
    schema = resources.files("coworkers.store").joinpath("schema.sql").read_text()
    async with pool.connection() as conn:
        # One advisory lock so replicas starting together do not race on CREATE TABLE.
        await conn.execute("SELECT pg_advisory_xact_lock(7426001)")
        await conn.execute(schema)  # type: ignore[arg-type]
