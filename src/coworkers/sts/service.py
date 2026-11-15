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
from sqlalchemy import and_, case, exists, func, select
from sqlalchemy.dialects.postgresql import insert

from coworkers import mesh, telemetry
from coworkers.mesh import Delegated, Found
from coworkers.policy import Effect, PolicyEngine, Request, team
from coworkers.store import audit
from coworkers.store.db import Conn, Pool, Row, fetch_one
from coworkers.store.tables import (
    agent_versions,
    agents,
    approvals,
    grants,
    live_grant,
    runs,
    sources,
)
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
        async with self._pool.begin() as conn:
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
                asked = insert(approvals).values(
                    run_id=run_id,
                    call_id=call_id,
                    action=action,
                    arguments=dict(arguments),
                    args_sha256=digest,
                    approver=approver,
                )
                same = approvals.c.args_sha256 == asked.excluded.args_sha256
                asked = asked.on_conflict_do_update(
                    index_elements=[approvals.c.run_id, approvals.c.call_id],
                    set_={
                        "action": asked.excluded.action,
                        "arguments": asked.excluded.arguments,
                        "args_sha256": asked.excluded.args_sha256,
                        "decision": case((same, approvals.c.decision)),
                        "decided_by": case((same, approvals.c.decided_by)),
                        "posted_at": case((same, approvals.c.posted_at)),
                    },
                ).returning(approvals.c.id)
                approval_id = await conn.scalar(asked)
                assert approval_id is not None
                return NeedsApproval(str(approval_id), approver, decision.reason)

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

    async def _deny(self, conn: Conn, run: Row, action: str, policies: tuple[str, ...]) -> Denied:
        await audit.append(
            conn,
            "decision",
            principal=run["principal"],
            agent_id=run["agent_id"],
            run_id=run["id"],
            detail={"action": action, "effect": Effect.DENY, "policies": list(policies)},
        )
        return Denied(", ".join(policies))


def _active(run: Row) -> bool:
    """Live agents act anywhere. A draft acts only in the console sandbox, where its own team
    tries it as themselves. Suspended and retired agents act nowhere."""
    if run["agent_status"] == "published":
        return True
    return run["agent_status"] == "draft" and run["venue"].get("sandbox") is True


async def _facts(conn: Conn, run_id: UUID, source_id: str, action: str) -> dict[str, Any] | None:
    run = await fetch_one(
        conn,
        select(
            runs,
            agents.c.status.label("agent_status"),
            agent_versions.c.manifest.label("agent_manifest"),
        )
        .join(agents, agents.c.id == runs.c.agent_id)
        .outerjoin(
            agent_versions,
            and_(
                agent_versions.c.agent_id == runs.c.agent_id,
                agent_versions.c.version == runs.c.agent_version,
            ),
        )
        .where(runs.c.id == run_id, runs.c.state == "running"),
    )
    if run is None:
        return None
    source = await fetch_one(conn, select(sources).where(sources.c.id == source_id))
    held = await fetch_one(
        conn,
        # A standing approval is the word of one person: it covers runs in their name only.
        select(
            func.bool_or(grants.c.action.is_(None)).label("access"),
            func.bool_or(
                and_(grants.c.action == action, grants.c.approved_by == run["principal"])
            ).label("standing"),
        ).where(
            grants.c.agent_id == run["agent_id"], grants.c.source_id == source_id, live_grant()
        ),
    )
    assert held is not None
    return {
        "run": run,
        "source": source,
        "access_grant": bool(held["access"]),
        "standing_grant": bool(held["standing"]),
    }


async def _approved(conn: Conn, run_id: UUID, call_id: str, digest: str) -> bool:
    """A human approved this exact call with these exact arguments."""
    return bool(
        await conn.scalar(select(exists().where(*_this_call(run_id, call_id, digest, "approved"))))
    )


async def _declined(conn: Conn, run_id: UUID, call_id: str, digest: str) -> str | None:
    return await conn.scalar(
        select(approvals.c.decided_by).where(*_this_call(run_id, call_id, digest, "denied"))
    )


def _this_call(run_id: UUID, call_id: str, digest: str, decision: str) -> tuple[Any, ...]:
    return (
        approvals.c.run_id == run_id,
        approvals.c.call_id == call_id,
        approvals.c.args_sha256 == digest,
        approvals.c.decision == decision,
    )
