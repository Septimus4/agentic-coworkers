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

from sqlalchemy import func, select

from coworkers.store.db import Conn, Pool
from coworkers.store.tables import audit_events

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
    conn: Conn,
    kind: str,
    *,
    principal: str | None = None,
    agent_id: str | None = None,
    run_id: UUID | None = None,
    detail: Mapping[str, Any],
) -> None:
    """Add one event. Runs inside the caller's transaction: the event and the state change
    it records commit together or not at all."""
    await conn.execute(select(func.pg_advisory_xact_lock(_LOCK)))
    last = select(audit_events.c.hash).order_by(audit_events.c.seq.desc()).limit(1)
    prev = await conn.scalar(last) or GENESIS
    at = datetime.now(UTC)
    digest = _digest(
        prev, at.isoformat(), kind, principal, agent_id, str(run_id) if run_id else None, detail
    )
    await conn.execute(
        audit_events.insert().values(
            at=at,
            kind=kind,
            principal=principal,
            agent_id=agent_id,
            run_id=run_id,
            detail=dict(detail),
            prev_hash=prev,
            hash=digest,
        )
    )


async def verify(pool: Pool) -> int | None:
    """Walk the chain. Returns the seq of the first broken row, or None if intact."""
    prev = GENESIS
    async with pool.connect() as conn:
        result = await conn.stream(select(audit_events).order_by(audit_events.c.seq))
        async for row in result.mappings():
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
