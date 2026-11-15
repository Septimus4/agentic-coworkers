"""The audience rule: an agent never says more than the room may hear.

An agent reads sources with the asker's permissions, so an answer can hold things other
people in a channel may not see. Connectors mark each item as open to every employee or not
(see ``connectors.base.item``); the action gateway records it per result. When a run used
anything restricted, its answer goes to the asker in a direct message and the channel gets a
one-line notice. The asker can then share the answer into the channel: a person widening the
audience, on the record, never the agent.

The rule is deliberately strict. It does not try to prove that everyone in a room could open
the item; it asks only whether every employee could.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import ColumnElement, FromClause, exists, func, or_, select

from coworkers.approvals import Outcome
from coworkers.store import audit
from coworkers.store.db import Pool, fetch_one
from coworkers.store.tables import actions, outbox, runs


def restricted(r: FromClause = runs) -> ColumnElement[bool]:
    """Over ``runs`` (or an alias of it): did this run read anything restricted, or continue
    from a run that did? Every query that decides who may see an answer uses this one rule."""
    return or_(
        func.coalesce(r.c.input["restricted_context"].astext, "false") == "true",
        exists().where(actions.c.run_id == r.c.id, actions.c.result["restricted"].astext == "true"),
    )


async def share(pool: Pool, run_id: UUID, user: str) -> Outcome:
    """The asker posts an answer they received privately into the place they asked."""
    shared_by = outbox.c.payload["shared_by"].astext
    answer = (
        select(outbox.c.payload)
        .where(outbox.c.run_id == runs.c.id, outbox.c.kind == "reply", shared_by.is_(None))
        .order_by(outbox.c.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    shared = exists().where(outbox.c.run_id == runs.c.id, shared_by.is_not(None))
    stmt = (
        select(runs.c.agent_id, runs.c.principal, answer.label("answer"), shared.label("shared"))
        .where(runs.c.id == run_id)
        .with_for_update(of=runs)
    )
    async with pool.begin() as conn:
        run = await fetch_one(conn, stmt)
        if run is None or run["answer"] is None:
            return Outcome(False, "There is nothing to share.")
        if user != run["principal"]:
            return Outcome(False, f"Only @{run['principal']} can share this answer.")
        if run["shared"]:
            return Outcome(False, "You already shared this answer.")
        await conn.execute(
            outbox.insert().values(
                run_id=run_id,
                kind="reply",
                payload={"text": run["answer"]["text"], "shared_by": user},
            )
        )
        await audit.append(
            conn,
            "answer.shared",
            principal=user,
            agent_id=run["agent_id"],
            run_id=run_id,
            detail={},
        )
    return Outcome(True, "Shared in the channel, under your name.")
