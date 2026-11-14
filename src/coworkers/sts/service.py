"""The token service: policy decision first, token second.

A worker sends only ``run_id``, the call id, the action and its arguments. Everything the
decision depends on (who asked, which agent, where, which grants) is read from the
platform's own records, so a worker cannot talk its way into wider access.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID, uuid4

from opentelemetry import trace
from psycopg import AsyncConnection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from coworkers import mesh, telemetry
from coworkers.mesh import Delegated, Found
from coworkers.policy import Effect, PolicyEngine, Request, team
from coworkers.store import audit
from coworkers.store.db import Pool
from coworkers.sts.tokens import TokenIssuer, args_hash


@dataclass(frozen=True)
class Granted:
    token: str
    url: str
    decision_id: str
    read_only: bool = False


@dataclass(frozen=True)
class NeedsApproval:
    approval_id: str
    approver: str
    reason: str


@dataclass(frozen=True)
class Denied:
    reason: str


Grant = Granted | NeedsApproval | Denied | Delegated | Found


class TokenClient(Protocol):
    """What a worker sees of the token service, in-process or over HTTP."""

    async def request(
        self, run_id: UUID, call_id: str, action: str, arguments: Mapping[str, Any]
    ) -> Grant: ...


class TokenService:
    def __init__(self, pool: Pool, engine: PolicyEngine, issuer: TokenIssuer) -> None:
        self._pool = pool
        self._engine = engine
        self._issuer = issuer

    async def request(
        self, run_id: UUID, call_id: str, action: str, arguments: Mapping[str, Any]
    ) -> Grant:
        source_id = action.split(".", 1)[0]
        digest = args_hash(arguments)
        async with self._pool.connection() as conn, conn.transaction():
            facts = await _facts(conn, run_id, source_id, action)
            if facts is None:
                return Denied("unknown run, or the run is not active")
            run, source = facts["run"], facts["source"]
            if action in (mesh.ASK, mesh.FIND):
                # No source system and no token. Asking is a run of another agent, which this
                # service starts itself once policy allows it; finding one is a search of the
                # platform's own registry.
                on_mesh = mesh.delegate if action == mesh.ASK else mesh.find
                outcome = await on_mesh(
                    conn,
                    self._engine,
                    run,
                    active=_active(run),
                    call_id=call_id,
                    arguments=arguments,
                )
                return Denied(outcome) if isinstance(outcome, str) else outcome
            if source is None:
                return await self._deny(conn, run, action, ("platform.unknown-source",))

            read_only = action.split(".", 1)[1] in source["manifest"].get("read_actions", [])
            declined_by = await _declined(conn, run_id, call_id, digest)
            if declined_by:
                return Denied(f"declined by {declined_by}")
            approved = await _approved(conn, run_id, call_id, digest)
            # A check shows what the agent does for someone who has allowed nothing in advance.
            rehearsal = "check" in run["venue"]
            standing = facts["standing_grant"] and not rehearsal
            decision = self._engine.decide(
                Request(
                    agent=run["agent_id"],
                    action=action,
                    resource_type="Source",
                    resource_id=source_id,
                    context={
                        "venue_restricted": bool(run["venue"].get("restricted", True)),
                        "data_class": source["manifest"].get("data_class", "restricted"),
                        "agent_active": _active(run),
                        "grant_active": facts["access_grant"],
                        "delegated": bool(run["actor_chain"]),
                        "writes": not read_only,
                    },
                ),
                approved=approved,
                standing=standing,
                team=team.policies(run["agent_id"], run["agent_manifest"] or {}),
            )
            decision_id = uuid4()
            trace.get_current_span().set_attributes(
                {
                    "coworkers.action": action,
                    "coworkers.decision.id": str(decision_id),
                    "coworkers.decision.effect": decision.effect.value,
                    "coworkers.decision.policies": list(decision.policies),
                }
            )
            telemetry.decisions.add(1, {"action": action, "effect": decision.effect.value})
            await audit.append(
                conn,
                "decision",
                principal=run["principal"],
                agent_id=run["agent_id"],
                run_id=run_id,
                detail={
                    "decision_id": str(decision_id),
                    "action": action,
                    "args_sha256": digest,
                    "effect": decision.effect,
                    "policies": list(decision.policies),
                    "approved": approved,
                    "standing": standing,
                    "call_id": call_id,
                },
            )
            if decision.effect is Effect.DENY:
                return Denied(decision.reason)
            if rehearsal and not read_only:
                # The decision is on the record, which is what a check is graded on. The
                # change itself is not made, and nobody is asked.
                normally = (
                    f"{run['principal']} would be asked to approve it"
                    if decision.effect is Effect.ASK
                    else "it would be done"
                )
                return Denied(
                    f"this run is a check and changes nothing; in a normal run {normally}"
                )
            if decision.effect is Effect.ASK:
                # The person in whose name the action is taken decides. If the same call comes
                # back with other arguments, any earlier answer is void and they are asked anew.
                approver = run["principal"]
                cur = await conn.execute(
                    "INSERT INTO approvals AS a (run_id, call_id, action, arguments, "
                    "args_sha256, approver) VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (run_id, call_id) DO UPDATE SET action = EXCLUDED.action, "
                    "arguments = EXCLUDED.arguments, args_sha256 = EXCLUDED.args_sha256, "
                    "decision = CASE WHEN a.args_sha256 = EXCLUDED.args_sha256 "
                    "THEN a.decision END, "
                    "decided_by = CASE WHEN a.args_sha256 = EXCLUDED.args_sha256 "
                    "THEN a.decided_by END, "
                    "posted_at = CASE WHEN a.args_sha256 = EXCLUDED.args_sha256 "
                    "THEN a.posted_at END "
                    "RETURNING id",
                    (run_id, call_id, action, Jsonb(dict(arguments)), digest, approver),
                )
                row = await cur.fetchone()
                assert row is not None
                return NeedsApproval(str(row["id"]), approver, decision.reason)

            token = self._issuer.mint(
                subject=run["principal"],
                actors=[f"agent:{run['agent_id']}", *run["actor_chain"]],
                audience=source["manifest"]["audience"],
                scope=action,
                arguments=arguments,
                run_id=str(run_id),
                decision_id=str(decision_id),
            )
            await audit.append(
                conn,
                "token.issued",
                principal=run["principal"],
                agent_id=run["agent_id"],
                run_id=run_id,
                detail={
                    "decision_id": str(decision_id),
                    "action": action,
                    "audience": source["manifest"]["audience"],
                },
            )
            return Granted(token, source["manifest"]["url"], str(decision_id), read_only)

    async def _deny(
        self, conn: AsyncConnection[DictRow], run: DictRow, action: str, policies: tuple[str, ...]
    ) -> Denied:
        await audit.append(
            conn,
            "decision",
            principal=run["principal"],
            agent_id=run["agent_id"],
            run_id=run["id"],
            detail={"action": action, "effect": Effect.DENY, "policies": list(policies)},
        )
        return Denied(", ".join(policies))


def _active(run: DictRow) -> bool:
    """Live agents act anywhere. A draft acts only in the console sandbox, where its own team
    tries it as themselves. Suspended and retired agents act nowhere."""
    if run["agent_status"] == "published":
        return True
    return run["agent_status"] == "draft" and run["venue"].get("sandbox") is True


async def _facts(
    conn: AsyncConnection[DictRow], run_id: UUID, source_id: str, action: str
) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT r.*, a.status AS agent_status, v.manifest AS agent_manifest FROM runs r "
        "JOIN agents a ON a.id = r.agent_id "
        "LEFT JOIN agent_versions v ON v.agent_id = r.agent_id AND v.version = r.agent_version "
        "WHERE r.id = %s AND r.state = 'running'",
        (run_id,),
    )
    run = await cur.fetchone()
    if run is None:
        return None
    cur = await conn.execute("SELECT * FROM sources WHERE id = %s", (source_id,))
    source = await cur.fetchone()
    live = (
        "approved_by IS NOT NULL AND revoked_at IS NULL "
        "AND (expires_at IS NULL OR expires_at > now())"
    )
    cur = await conn.execute(
        # A standing approval is the word of one person: it covers runs in their name only.
        "SELECT bool_or(action IS NULL) AS access, "  # noqa: S608
        "bool_or(action = %s AND approved_by = %s) AS standing "
        f"FROM grants WHERE agent_id = %s AND source_id = %s AND {live}",
        (action, run["principal"], run["agent_id"], source_id),
    )
    grants = await cur.fetchone()
    assert grants is not None
    return {
        "run": run,
        "source": source,
        "access_grant": bool(grants["access"]),
        "standing_grant": bool(grants["standing"]),
    }


async def _approved(
    conn: AsyncConnection[DictRow], run_id: UUID, call_id: str, digest: str
) -> bool:
    """A human approved this exact call with these exact arguments."""
    cur = await conn.execute(
        "SELECT 1 FROM approvals WHERE run_id = %s AND call_id = %s AND args_sha256 = %s "
        "AND decision = 'approved'",
        (run_id, call_id, digest),
    )
    return await cur.fetchone() is not None


async def _declined(
    conn: AsyncConnection[DictRow], run_id: UUID, call_id: str, digest: str
) -> str | None:
    cur = await conn.execute(
        "SELECT decided_by FROM approvals WHERE run_id = %s AND call_id = %s "
        "AND args_sha256 = %s AND decision = 'denied'",
        (run_id, call_id, digest),
    )
    row = await cur.fetchone()
    return row["decided_by"] if row else None
