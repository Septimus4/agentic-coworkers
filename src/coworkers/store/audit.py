"""Append-only audit log, hash-chained so a removed or edited row is detectable.

Audit answers "who did what, on whose authority". It stores references and hashes, not
content, and is kept apart from traces, which answer "why was it slow or wrong".
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from coworkers.store.db import Pool

GENESIS = "0" * 64
_LOCK = 7426002


def _digest(
    prev: str,
    at: str,
    kind: str,
    principal: str | None,
    agent_id: str | None,
    run_id: str | None,
    detail: Mapping[str, Any],
) -> str:
    body = json.dumps(
        [prev, at, kind, principal, agent_id, run_id, detail],
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(body.encode()).hexdigest()


async def append(
    conn: AsyncConnection[DictRow],
    kind: str,
    *,
    principal: str | None = None,
    agent_id: str | None = None,
    run_id: UUID | None = None,
    detail: Mapping[str, Any],
) -> None:
    """Add one event. Runs inside the caller's transaction: the event and the state change
    it records commit together or not at all."""
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
    cur = await conn.execute("SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1")
    row = await cur.fetchone()
    prev = row["hash"] if row else GENESIS
    at = datetime.now(UTC)
    digest = _digest(
        prev, at.isoformat(), kind, principal, agent_id, str(run_id) if run_id else None, detail
    )
    await conn.execute(
        "INSERT INTO audit_events (at, kind, principal, agent_id, run_id, detail, prev_hash, hash)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (at, kind, principal, agent_id, run_id, Jsonb(dict(detail)), prev, digest),
    )


async def verify(pool: Pool) -> int | None:
    """Walk the chain. Returns the seq of the first broken row, or None if intact."""
    prev = GENESIS
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT * FROM audit_events ORDER BY seq")
        async for row in cur:
            expected = _digest(
                prev,
                row["at"].astimezone(UTC).isoformat(),
                row["kind"],
                row["principal"],
                row["agent_id"],
                str(row["run_id"]) if row["run_id"] else None,
                row["detail"],
            )
            if row["prev_hash"] != prev or row["hash"] != expected:
                return row["seq"]
            prev = row["hash"]
    return None
