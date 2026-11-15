"""The run queue, on Postgres.

Delivery in is at-least-once (surfaces reconnect and replay); ``event_key`` makes the run
exactly-once. Workers claim with ``FOR UPDATE SKIP LOCKED`` and hold a lease they must
renew; a worker that dies simply lets its lease expire and another picks the run up.
A run waiting for a human is ``waiting_approval`` and holds no worker.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, exists, func, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert

from coworkers.store.db import Conn, Pool, Row, changed, fetch_all, fetch_one
from coworkers.store.tables import outbox, run_steps, runs

MAX_ATTEMPTS = 3


def _lease(seconds: int) -> Any:
    return func.now() + timedelta(seconds=seconds)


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
    stmt = (
        insert(runs)
        .values(
            agent_id=agent_id,
            agent_version=agent_version,
            event_key=event_key,
            principal=principal,
            actor_chain=list(actor_chain),
            venue=dict(venue),
            input=dict(input),
            trace_context=dict(trace_context or {}),
            state="done" if answered else "queued",
            finished_at=datetime.now(UTC) if answered else None,
        )
        .on_conflict_do_nothing(index_elements=[runs.c.event_key])
        .returning(runs.c.id)
    )
    async with pool.begin() as conn:
        return await conn.scalar(stmt)


async def claim(
    pool: Pool, *, worker: str, lease_seconds: int, per_agent: int = 1_000_000
) -> Row | None:
    """Take the oldest run that is queued, or running with an expired lease.

    Runs of an agent that already has ``per_agent`` in progress go last: they are taken only
    when no other agent has a run waiting. One busy team's backlog therefore cannot hold the
    workers while others wait, and does not leave them idle when nobody else does. A slot
    taken that way is held until its run ends, so a team that arrives just after waits for
    the next one to come free. The cap is approximate under concurrent claims.

    ``attempts`` counts claims. A run past ``MAX_ATTEMPTS`` keeps killing its worker; the
    caller ends it with an apology instead of running it again."""

    # Computed once per claim from the few running rows, not once per waiting run.
    busy = runs.alias("busy")
    full = (
        select(busy.c.agent_id)
        .where(busy.c.state == "running", busy.c.locked_until >= func.now())
        .group_by(busy.c.agent_id)
        .having(func.count() >= per_agent)
    )

    def oldest(*, capped: bool) -> Any:
        r = runs.alias("r")
        return (
            select(r.c.id)
            .where(
                or_(
                    r.c.state == "queued",
                    and_(r.c.state == "running", r.c.locked_until < func.now()),
                ),
                r.c.agent_id.not_in(full) if capped else true(),
            )
            .order_by(r.c.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )

    # Postgres evaluates the second subquery only when the first finds nothing.
    stmt = (
        update(runs)
        .where(runs.c.id == func.coalesce(oldest(capped=True), oldest(capped=False)))
        .values(
            state="running",
            locked_by=worker,
            attempts=runs.c.attempts + 1,
            started_at=func.coalesce(runs.c.started_at, func.now()),
            locked_until=_lease(lease_seconds),
        )
        .returning(*runs.c)
    )
    async with pool.begin() as conn:
        return await fetch_one(conn, stmt)


async def heartbeat(pool: Pool, run_id: UUID, *, worker: str, lease_seconds: int) -> bool:
    """Extend the lease. False means the run was lost to another worker: stop working on it."""
    stmt = (
        update(runs)
        .where(runs.c.id == run_id, runs.c.locked_by == worker, runs.c.state == "running")
        .values(locked_until=_lease(lease_seconds))
    )
    async with pool.begin() as conn:
        return await changed(conn, stmt) == 1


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
    end = (
        update(runs)
        .where(runs.c.id == run_id, runs.c.locked_by == worker)
        .values(
            state="failed" if error else "done",
            error=error,
            usage=dict(usage),
            finished_at=func.now(),
            locked_by=None,
            locked_until=None,
        )
    )
    async with pool.begin() as conn:
        if await changed(conn, end) != 1:
            return False
        if reply is not None:
            await conn.execute(
                outbox.insert().values(run_id=run_id, kind="reply", payload={"text": reply})
            )
        return True


async def suspend(pool: Pool, run_id: UUID, *, worker: str, on_agent: bool = False) -> None:
    """Park the run until a human decides, or (``on_agent``) until the agents it consulted
    have answered. The worker is free immediately."""
    mine = and_(runs.c.id == run_id, runs.c.locked_by == worker)
    async with pool.begin() as conn:
        if not on_agent:
            await conn.execute(
                update(runs)
                .where(mine)
                .values(state="waiting_approval", locked_by=None, locked_until=None)
            )
            return
        # A consulted agent may finish at this very moment. Both sides lock this row first,
        # so either we see its answer here and go straight back on the queue, or it sees us
        # waiting and puts us back.
        await conn.execute(select(runs.c.id).where(runs.c.id == run_id).with_for_update())
        child = runs.alias("c")
        consulting = exists().where(
            child.c.venue["parent_run"].astext == str(run_id),
            child.c.state.not_in(("done", "failed")),
        )
        await conn.execute(
            update(runs)
            .where(mine)
            .values(
                state=case((consulting, "waiting_agent"), else_="queued"),
                locked_by=None,
                locked_until=None,
            )
        )


async def resume(conn: Conn, run_id: UUID) -> bool:
    """Put a parked run back on the queue, in the transaction that records the decision."""
    stmt = (
        update(runs)
        .where(runs.c.id == run_id, runs.c.state == "waiting_approval")
        .values(state="queued", attempts=0)
    )
    return await changed(conn, stmt) == 1


async def save_steps(pool: Pool, run_id: UUID, messages: Sequence[Mapping[str, Any]]) -> None:
    """Persist the conversation so the run can resume on any worker.

    A conversation only grows, and this is called after every turn, so only the messages
    that are not stored yet are written."""
    async with pool.begin() as conn:
        stored = await conn.scalar(
            select(func.count()).select_from(run_steps).where(run_steps.c.run_id == run_id)
        )
        new = [
            {"run_id": run_id, "seq": i, "message": dict(m)}
            for i, m in enumerate(messages)
            if i >= (stored or 0)
        ]
        if new:
            await conn.execute(insert(run_steps).on_conflict_do_nothing(), new)


async def started_recently(pool: Pool, principal: str, *, seconds: int = 60) -> int:
    """How many runs this person started in the last ``seconds`` (not counting the runs of
    agents consulted on their behalf). Surfaces use it to turn a flood away at the door."""
    stmt = (
        select(func.count())
        .select_from(runs)
        .where(
            runs.c.principal == principal,
            runs.c.created_at > func.now() - timedelta(seconds=seconds),
            runs.c.venue["surface"].astext.is_distinct_from("agent"),
        )
    )
    async with pool.begin() as conn:
        return await conn.scalar(stmt) or 0


async def load_steps(pool: Pool, run_id: UUID) -> list[dict[str, Any]]:
    stmt = select(run_steps.c.message).where(run_steps.c.run_id == run_id).order_by(run_steps.c.seq)
    async with pool.begin() as conn:
        return [row["message"] for row in await fetch_all(conn, stmt)]
