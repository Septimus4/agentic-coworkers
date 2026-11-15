"""Small helpers for tests that set up or inspect rows directly, one transaction each."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import Executable, Table

from coworkers.store import tables
from coworkers.store.db import Pool, Row, fetch_all, fetch_one


async def insert(pool: Pool, table: Table, *rows: Mapping[str, Any]) -> None:
    async with pool.begin() as conn:
        await conn.execute(table.insert(), [dict(r) for r in rows])


async def query(pool: Pool, stmt: Executable) -> list[Row]:
    async with pool.begin() as conn:
        return await fetch_all(conn, stmt)


async def query_one(pool: Pool, stmt: Executable) -> Row | None:
    async with pool.begin() as conn:
        return await fetch_one(conn, stmt)


async def scalar(pool: Pool, stmt: Executable) -> Any:
    async with pool.begin() as conn:
        return await conn.scalar(stmt)


async def execute(pool: Pool, stmt: Executable) -> None:
    async with pool.begin() as conn:
        await conn.execute(stmt)


async def add_source(
    pool: Pool, source_id: str, manifest: Mapping[str, Any], owner: str = "team-it"
) -> None:
    await insert(pool, tables.sources, {"id": source_id, "owner": owner, "manifest": manifest})


async def add_grant(
    pool: Pool,
    source_id: str,
    *,
    agent_id: str = "eng-oncall",
    requested_by: str = "lee.kowalski",
    approved_by: str | None = "sam.owner",
    **more: Any,
) -> None:
    """Access to a source (or, with ``action``, a standing approval), approved unless told."""
    row = {
        "agent_id": agent_id,
        "source_id": source_id,
        "requested_by": requested_by,
        "approved_by": approved_by,
        **more,
    }
    await insert(pool, tables.grants, row)


async def add_version(
    pool: Pool,
    manifest: Mapping[str, Any],
    *,
    agent_id: str = "eng-oncall",
    version: int = 1,
    created_by: str = "lee.kowalski",
    **more: Any,
) -> None:
    row = {
        "agent_id": agent_id,
        "version": version,
        "manifest": dict(manifest),
        "created_by": created_by,
        **more,
    }
    await insert(pool, tables.agent_versions, row)
