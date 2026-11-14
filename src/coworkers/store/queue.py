"""The run queue, on Postgres.

Delivery in is at-least-once (surfaces reconnect and replay); ``event_key`` makes the run
exactly-once. Workers claim with ``FOR UPDATE SKIP LOCKED`` and hold a lease they must
renew; a worker that dies simply lets its lease expire and another picks the run up.
A run waiting for a human is ``waiting_approval`` and holds no worker.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from coworkers.store.db import Pool

MAX_ATTEMPTS = 3


async def enqueue(
    pool: Pool,
    *,
    agent_id: str,
    agent_version: int,
    event_key: str,
    principal: str,
    venue: Mapping[str, Any],
    input: Mapping[str, Any],
    actor_chain: Sequence[str] = (),
    trace_context: Mapping[str, str] | None = None,
    answered: bool = False,
) -> UUID | None:
    """Create a queued run. Returns None if this event was already accepted.

    ``answered`` records a request the surface handled itself (a menu of skills): it is stored
    as a finished run, so buttons can refer to it, and no worker picks it up.
    """
    async with pool.connection() as conn:
        cur = await conn.execute(
            """
            INSERT INTO runs (agent_id, agent_version, event_key, principal, actor_chain,
                              venue, input, trace_context, state, finished_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (event_key) DO NOTHING
            RETURNING id
            """,
            (
                agent_id,
                agent_version,
                event_key,
                principal,
                list(actor_chain),
                Jsonb(dict(venue)),
                Jsonb(dict(input)),
                Jsonb(dict(trace_context or {})),
                "done" if answered else "queued",
                datetime.now(UTC) if answered else None,
            ),
        )
        row = await cur.fetchone()
        return row["id"] if row else None


async def claim(
    pool: Pool, *, worker: str, lease_seconds: int, per_agent: int = 1_000_000
) -> DictRow | None:
    """Take the oldest run that is queued, or running with an expired lease.

    Runs of an agent that already has ``per_agent`` in progress are passed over, so one busy
    team's backlog cannot hold every worker. The cap is approximate under concurrent claims.

    ``attempts`` counts claims. A run past ``MAX_ATTEMPTS`` keeps killing its worker; the
    caller ends it with an apology instead of running it again."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """
            UPDATE runs SET state = 'running', locked_by = %s, attempts = attempts + 1,
                            started_at = COALESCE(started_at, now()),
                            locked_until = now() + make_interval(secs => %s)
            WHERE id = (
                SELECT r.id FROM runs r
                WHERE (r.state = 'queued' OR (r.state = 'running' AND r.locked_until < now()))
                  AND (SELECT count(*) FROM runs busy WHERE busy.agent_id = r.agent_id
                       AND busy.state = 'running' AND busy.locked_until >= now()) < %s
                ORDER BY r.created_at
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING *
            """,
            (worker, lease_seconds, per_agent),
        )
        return await cur.fetchone()


async def heartbeat(pool: Pool, run_id: UUID, *, worker: str, lease_seconds: int) -> bool:
    """Extend the lease. False means the run was lost to another worker: stop working on it."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE runs SET locked_until = now() + make_interval(secs => %s) "
            "WHERE id = %s AND locked_by = %s AND state = 'running'",
            (lease_seconds, run_id, worker),
        )
        return cur.rowcount == 1


async def finish(
    pool: Pool,
    run_id: UUID,
    *,
    worker: str,
    usage: Mapping[str, Any],
    error: str | None = None,
    reply: str | None = None,
) -> bool:
    """End the run and leave its reply for the surface, in one transaction.

    False if this worker no longer holds the run (its lease ran out and another took over):
    nothing is written then, so a person never gets two answers."""
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "UPDATE runs SET state = %s, error = %s, usage = %s, finished_at = now(), "
            "locked_by = NULL, locked_until = NULL WHERE id = %s AND locked_by = %s",
            ("failed" if error else "done", error, Jsonb(dict(usage)), run_id, worker),
        )
        if cur.rowcount != 1:
            return False
        if reply is not None:
            await conn.execute(
                "INSERT INTO outbox (run_id, kind, payload) VALUES (%s, 'reply', %s)",
                (run_id, Jsonb({"text": reply})),
            )
        return True


async def suspend(pool: Pool, run_id: UUID, *, worker: str, on_agent: bool = False) -> None:
    """Park the run until a human decides, or (``on_agent``) until the agents it consulted
    have answered. The worker is free immediately."""
    async with pool.connection() as conn, conn.transaction():
        if not on_agent:
            await conn.execute(
                "UPDATE runs SET state = 'waiting_approval', locked_by = NULL, "
                "locked_until = NULL WHERE id = %s AND locked_by = %s",
                (run_id, worker),
            )
            return
        # A consulted agent may finish at this very moment. Both sides lock this row first,
        # so either we see its answer here and go straight back on the queue, or it sees us
        # waiting and puts us back.
        await conn.execute("SELECT 1 FROM runs WHERE id = %s FOR UPDATE", (run_id,))
        await conn.execute(
            "UPDATE runs SET state = CASE WHEN EXISTS (SELECT 1 FROM runs c "
            "WHERE c.venue->>'parent_run' = %s AND c.state NOT IN ('done', 'failed')) "
            "THEN 'waiting_agent' ELSE 'queued' END, locked_by = NULL, locked_until = NULL "
            "WHERE id = %s AND locked_by = %s",
            (str(run_id), run_id, worker),
        )


async def resume(conn: AsyncConnection[DictRow], run_id: UUID) -> bool:
    """Put a parked run back on the queue, in the transaction that records the decision."""
    cur = await conn.execute(
        "UPDATE runs SET state = 'queued', attempts = 0 "
        "WHERE id = %s AND state = 'waiting_approval'",
        (run_id,),
    )
    return cur.rowcount == 1


async def save_steps(pool: Pool, run_id: UUID, messages: Sequence[Mapping[str, Any]]) -> None:
    """Persist the conversation so the run can resume on any worker.

    A conversation only grows, and this is called after every turn, so only the messages
    that are not stored yet are written."""
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute("SELECT count(*) AS n FROM run_steps WHERE run_id = %s", (run_id,))
        row = await cur.fetchone()
        stored = row["n"] if row else 0
        async with conn.cursor() as cur:
            await cur.executemany(
                "INSERT INTO run_steps (run_id, seq, message) VALUES (%s, %s, %s) "
                "ON CONFLICT (run_id, seq) DO NOTHING",
                [(run_id, i, Jsonb(dict(m))) for i, m in enumerate(messages) if i >= stored],
            )


async def started_recently(pool: Pool, principal: str, *, seconds: int = 60) -> int:
    """How many runs this person started in the last ``seconds`` (not counting the runs of
    agents consulted on their behalf). Surfaces use it to turn a flood away at the door."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT count(*) AS n FROM runs WHERE principal = %s "
            "AND created_at > now() - make_interval(secs => %s) "
            "AND venue->>'surface' IS DISTINCT FROM 'agent'",
            (principal, seconds),
        )
        row = await cur.fetchone()
        return row["n"] if row else 0


async def load_steps(pool: Pool, run_id: UUID) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT message FROM run_steps WHERE run_id = %s ORDER BY seq", (run_id,)
        )
        return [row["message"] for row in await cur.fetchall()]
