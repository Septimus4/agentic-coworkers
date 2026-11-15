"""tables.py describes what schema.sql creates: the two cannot drift apart unnoticed."""

from typing import Any

from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql

from coworkers.store.db import Pool
from coworkers.store.tables import metadata

DIALECT = postgresql.dialect()


def _shape(columns: Any) -> dict[str, tuple[str, bool]]:
    return {c["name"]: (c["type"].compile(dialect=DIALECT), c["nullable"]) for c in columns}


async def test_every_table_matches_the_database(pool: Pool) -> None:
    def live(conn: Any) -> dict[str, dict[str, tuple[str, bool]]]:
        found = inspect(conn)
        return {name: _shape(found.get_columns(name)) for name in metadata.tables}

    async with pool.connect() as conn:
        database = await conn.run_sync(live)
    described = {
        name: _shape({"name": c.name, "type": c.type, "nullable": c.nullable} for c in table.c)
        for name, table in metadata.tables.items()
    }
    assert described == database


async def test_every_table_in_the_database_is_described(pool: Pool) -> None:
    async with pool.connect() as conn:
        names = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
    assert names == set(metadata.tables)
