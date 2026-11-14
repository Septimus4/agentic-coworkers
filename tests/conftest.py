"""Shared fixtures. Database tests run against the platform Postgres and skip without it."""

from collections.abc import AsyncIterator

import psycopg
import pytest

from coworkers.config import get_settings
from coworkers.store.db import Pool, apply_schema, open_pool

TEST_DATABASE = "coworkers_test"


def _test_database_url() -> str:
    """Tests truncate tables, so they get their own database next to the real one."""
    url = get_settings().database_url
    try:
        with psycopg.connect(url, connect_timeout=2, autocommit=True) as conn:
            exists = conn.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DATABASE,)
            ).fetchone()
            if not exists:
                conn.execute(f"CREATE DATABASE {TEST_DATABASE}")
    except psycopg.OperationalError:
        pytest.skip("platform database is not running")
    return url.rsplit("/", 1)[0] + f"/{TEST_DATABASE}"


@pytest.fixture
async def pool() -> AsyncIterator[Pool]:
    url = _test_database_url()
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
