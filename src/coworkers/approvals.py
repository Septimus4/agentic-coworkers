"""Human decisions on actions that policy says need one.

The card a person sees carries the exact payload. Each button carries a signature made with
a key that only the surface (which posts the card) and the API (which receives the click)
hold. Workers do not have it, so a worker cannot approve its own request.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from coworkers import telemetry
from coworkers.store import audit
from coworkers.store.db import Pool

Choice = Literal["approve", "approve_30d", "decline"]
CHOICES: tuple[Choice, ...] = ("approve", "approve_30d", "decline")
STANDING_DAYS = 30


def sign(secret: str, *parts: str) -> str:
    """Signature a button carries, over what it stands for (an approval and a choice, a skill
    and the run it follows, ...). Only the surface and the API hold the key."""
    return hmac.new(secret.encode(), ":".join(parts).encode(), hashlib.sha256).hexdigest()


def verify(secret: str, signature: str, *parts: str) -> bool:
    return bool(secret) and hmac.compare_digest(sign(secret, *parts), signature)


@dataclass(frozen=True)
class Outcome:
    accepted: bool
    message: str


async def decide(pool: Pool, approval_id: UUID, choice: Choice, user: str) -> Outcome:
    """Record ``user``'s decision and put the parked run back on the queue."""
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "SELECT a.*, r.agent_id, r.principal, r.trace_context FROM approvals a "
            "JOIN runs r ON r.id = a.run_id "
            "WHERE a.id = %s FOR UPDATE OF a",
            (approval_id,),
        )
        approval = await cur.fetchone()
        if approval is None:
            return Outcome(False, "This request no longer exists.")
        if user != approval["approver"]:
            return Outcome(False, f"Only @{approval['approver']} can decide this.")
        if approval["decision"]:
            return Outcome(False, f"Already {approval['decision']} by @{approval['decided_by']}.")

        decision = "denied" if choice == "decline" else "approved"
        await conn.execute(
            "UPDATE approvals SET decision = %s, decided_by = %s, decided_at = now() WHERE id = %s",
            (decision, user, approval_id),
        )
        if choice == "approve_30d":
            # A standing grant: this person's, for this agent and action, expiring, revocable.
            await conn.execute(
                "INSERT INTO grants (agent_id, source_id, action, requested_by, approved_by, "
                "expires_at) VALUES (%s, %s, %s, %s, %s, now() + make_interval(days => %s))",
                (
                    approval["agent_id"],
                    approval["action"].split(".", 1)[0],
                    approval["action"],
                    f"agent:{approval['agent_id']}",
                    user,
                    STANDING_DAYS,
                ),
            )
        await audit.append(
            conn,
            "approval.decided",
            principal=user,
            agent_id=approval["agent_id"],
            run_id=approval["run_id"],
            detail={
                "approval_id": str(approval_id),
                "action": approval["action"],
                "args_sha256": approval["args_sha256"],
                "decision": decision,
                "standing_days": STANDING_DAYS if choice == "approve_30d" else None,
            },
        )
        await conn.execute(
            "UPDATE runs SET state = 'queued', attempts = 0 "
            "WHERE id = %s AND state = 'waiting_approval'",
            (approval["run_id"],),
        )

    # The wait for a human is visible in the trace as the gap before this span.
    with telemetry.tracer.start_as_current_span(
        "approval.decided",
        context=telemetry.context_from(approval["trace_context"]),
        attributes={
            "coworkers.action": approval["action"],
            "coworkers.approval.decision": decision,
            "coworkers.approval.standing": choice == "approve_30d",
        },
    ):
        pass

    action = f"`{approval['action']}`"
    if choice == "decline":
        return Outcome(True, f"❌ @{user} declined {action}.")
    if choice == "approve_30d":
        return Outcome(
            True, f"✅ @{user} approved {action}, and allowed it for {STANDING_DAYS} days."
        )
    return Outcome(True, f"✅ @{user} approved {action}.")
