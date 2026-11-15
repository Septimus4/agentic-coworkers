"""Database access: one async engine, schema applied on start.

Queries are built with SQLAlchemy Core from the tables in ``tables.py``; no module writes SQL
text. Core rather than the ORM: transactions stay explicit (``pool.begin()``), so a state
change and its audit event visibly commit together, and claims keep ``SKIP LOCKED``.
"""

from __future__ import annotations

from importlib import resources
from typing import Any

from sqlalchemy import Executable, func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

# The engine owns the connection pool; callers keep calling it the pool.
Pool = AsyncEngine
Conn = AsyncConnection
Row = dict[str, Any]

_SCHEMA_LOCK = 7426001


def driver_url(url: str) -> str:
    """Settings hold a plain ``postgresql://`` URL; the engine needs the driver named."""
    for scheme in ("postgresql://", "postgres://"):
        if url.startswith(scheme):
            return "postgresql+psycopg://" + url.removeprefix(scheme)
    return url


async def open_pool(database_url: str, *, max_size: int = 10) -> Pool:
    return create_async_engine(
        driver_url(database_url), pool_size=max_size, max_overflow=0, pool_pre_ping=True
    )


async def connect_alone(database_url: str) -> Conn:
    """One connection outside the pool, in autocommit, for session locks that must last
    exactly as long as it does."""
    engine = create_async_engine(
        driver_url(database_url), poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    return await engine.connect()


async def apply_schema(pool: Pool) -> None:
    schema = resources.files("coworkers.store").joinpath("schema.sql").read_text()
    async with pool.begin() as conn:
        # One advisory lock so replicas starting together do not race on CREATE TABLE.
        await conn.execute(select(func.pg_advisory_xact_lock(_SCHEMA_LOCK)))
        # The DDL file is the one place SQL text remains: it creates what tables.py describes.
        # It goes to the driver as is, so its ``%`` signs are not read as parameters.
        raw = await conn.get_raw_connection()
        driver: Any = raw.driver_connection
        await driver.execute(schema)


async def fetch_one(conn: Conn, stmt: Executable) -> Row | None:
    """The first row as a plain dict, or None."""
    row = (await conn.execute(stmt)).mappings().first()
    return dict(row) if row is not None else None


async def fetch_all(conn: Conn, stmt: Executable) -> list[Row]:
    """Every row as a plain dict."""
    return [dict(row) for row in (await conn.execute(stmt)).mappings()]


async def changed(conn: Conn, stmt: Executable) -> int:
    """Run an UPDATE or DELETE; how many rows it touched."""
    return (await conn.execute(stmt)).rowcount  # type: ignore[attr-defined]
