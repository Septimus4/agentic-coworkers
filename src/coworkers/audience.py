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

from psycopg.types.json import Jsonb

from coworkers.approvals import Outcome
from coworkers.store import audit
from coworkers.store.db import Pool

# SQL over ``runs r``: did this run read anything restricted, or continue from a run that did?
RESTRICTED_RUN = (
    "(COALESCE(r.input->>'restricted_context', 'false') = 'true' OR EXISTS (SELECT 1 FROM "
    "actions x WHERE x.run_id = r.id AND x.result->>'restricted' = 'true'))"
)


async def share(pool: Pool, run_id: UUID, user: str) -> Outcome:
    """The asker posts an answer they received privately into the place they asked."""
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "SELECT r.agent_id, r.principal, "
            "(SELECT o.payload FROM outbox o WHERE o.run_id = r.id AND o.kind = 'reply' "
            " AND o.payload->>'shared_by' IS NULL ORDER BY o.id DESC LIMIT 1) AS answer, "
            "EXISTS (SELECT 1 FROM outbox o WHERE o.run_id = r.id "
            " AND o.payload->>'shared_by' IS NOT NULL) AS shared "
            "FROM runs r WHERE r.id = %s FOR UPDATE",
            (run_id,),
        )
        run = await cur.fetchone()
        if run is None or run["answer"] is None:
            return Outcome(False, "There is nothing to share.")
        if user != run["principal"]:
            return Outcome(False, f"Only @{run['principal']} can share this answer.")
        if run["shared"]:
            return Outcome(False, "You already shared this answer.")
        await conn.execute(
            "INSERT INTO outbox (run_id, kind, payload) VALUES (%s, 'reply', %s)",
            (run_id, Jsonb({"text": run["answer"]["text"], "shared_by": user})),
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
