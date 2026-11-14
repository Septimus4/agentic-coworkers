"""Shared fixtures. Database tests run against the platform Postgres and skip without it."""

from collections.abc import AsyncIterator

import psycopg
import pytest

from coworkers.config import get_settings
from coworkers.store.db import Pool, apply_schema, open_pool


@pytest.fixture
async def pool() -> AsyncIterator[Pool]:
    url = get_settings().database_url
    try:
        psycopg.connect(url, connect_timeout=2).close()
    except psycopg.OperationalError:
        pytest.skip("platform database is not running")
    pool = await open_pool(url, max_size=8)
    await apply_schema(pool)
    async with pool.connection() as conn:
        await conn.execute("TRUNCATE agents, sources, runs, audit_events RESTART IDENTITY CASCADE")
        await conn.execute(
            "INSERT INTO agents (id, home_channel, sponsor, status, published_version) "
            "VALUES ('eng-oncall', 'team-eng-sre-core', 'lee.kowalski', 'published', 1)"
        )
    yield pool
    await pool.close()
