"""The mesh: one team's agent consulting another team's.

``agents.ask(agent, question)`` is an action like any other: policy decides it, the audit log
records it, the trace shows it. The consulted agent runs as a run of its own, for the same
person, under its own team's instructions and with its own team's sources. Two things follow.

- Consulting cannot widen access. The subject of every token is still the human who asked, so
  the consulted agent can say nothing that person could not have got by asking it directly,
  and whatever it read comes back through the audience rule.
- Nobody acts through a middleman. A consulted agent only reads (a platform ceiling), so each
  change has exactly one agent and one accountable person behind it.

Chains are short (depth 2), cannot loop, and one request may consult at most four times. The
asking run waits in ``waiting_agent`` and holds no worker; the answer is written into its
action ledger, exactly where a connector's result would be.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from opentelemetry import trace
from psycopg import AsyncConnection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from coworkers import telemetry
from coworkers.audience import RESTRICTED_RUN
from coworkers.policy import Effect, PolicyEngine, Request, team
from coworkers.store import audit
from coworkers.store.db import Pool

ASK = "agents.ask"
MAX_DEPTH = 2


@dataclass(frozen=True)
class Delegated:
    """Another agent was asked. The answer arrives later, in the asking run's ledger."""

    run_id: str
    agent: str


async def delegate(
    conn: AsyncConnection[DictRow],
    engine: PolicyEngine,
    run: DictRow,
    *,
    active: bool,
    call_id: str,
    arguments: Mapping[str, Any],
) -> Delegated | str:
    """Decide and start a consultation. Returns the child run, or why it was refused."""
    callee_id = str(arguments.get("agent", "")).lstrip("@").strip()
    question = str(arguments.get("question", "")).strip()
    event_key = f"ask:{run['id']}:{call_id}"
    cur = await conn.execute("SELECT id FROM runs WHERE event_key = %s", (event_key,))
    if existing := await cur.fetchone():
        return Delegated(str(existing["id"]), callee_id)  # asked already; still waiting
    if not question:
        return "agents.ask needs a question"

    cur = await conn.execute(
        "SELECT status, published_version FROM agents WHERE id = %s", (callee_id,)
    )
    callee = await cur.fetchone()
    root = run["venue"].get("root_run") or str(run["id"])
    cur = await conn.execute(
        "SELECT count(*) AS n FROM runs WHERE venue->>'root_run' = %s", (root,)
    )
    used = await cur.fetchone()
    assert used is not None
    chain = [f"agent:{run['agent_id']}", *run["actor_chain"]]
    decision = engine.decide(
        Request(
            agent=run["agent_id"],
            action=ASK,
            resource_type="Agent",
            resource_id=callee_id,
            context={
                "venue_restricted": bool(run["venue"].get("restricted", True)),
                "data_class": "internal",
                "agent_active": active,
                "grant_active": True,  # the mesh is open; what the callee may read is its own
                "delegated": bool(run["actor_chain"]),
                "writes": False,
                "callee_active": bool(callee) and callee["status"] == "published",
                "delegation_depth": len(run["actor_chain"]),
                "delegation_cycle": f"agent:{callee_id}" in chain,
                "delegations_used": used["n"],
            },
        ),
        team=team.policies(run["agent_id"], run.get("agent_manifest") or {}),
    )
    decision_id = uuid4()
    await audit.append(
        conn,
        "decision",
        principal=run["principal"],
        agent_id=run["agent_id"],
        run_id=run["id"],
        detail={
            "decision_id": str(decision_id),
            "action": ASK,
            "callee": callee_id,
            "effect": decision.effect,
            "policies": list(decision.policies),
            "call_id": call_id,
        },
    )
    telemetry.decisions.add(1, {"action": ASK, "effect": decision.effect.value})
    trace.get_current_span().set_attributes(
        {
            "coworkers.action": ASK,
            "coworkers.mesh.callee": callee_id,
            "coworkers.mesh.depth": len(run["actor_chain"]),
            "coworkers.decision.id": str(decision_id),
            "coworkers.decision.effect": decision.effect.value,
            "coworkers.decision.policies": list(decision.policies),
        }
    )
    if decision.effect is not Effect.ALLOW or callee is None:
        return decision.reason

    venue = {
        "surface": "agent",
        "restricted": False,
        "channel_name": run["venue"].get("channel_name"),
        "parent_run": str(run["id"]),
        "parent_call": call_id,
        "root_run": root,
        "decision_id": str(decision_id),
    }
    cur = await conn.execute(
        "INSERT INTO runs (agent_id, agent_version, event_key, principal, actor_chain, venue, "
        "input, trace_context) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            callee_id,
            callee["published_version"],
            event_key,
            run["principal"],  # still the person: the callee acts for them, not for the caller
            chain,
            Jsonb(venue),
            Jsonb({"text": question, "asked_by": run["agent_id"]}),
            Jsonb(telemetry.carrier()),
        ),
    )
    child = await cur.fetchone()
    assert child is not None
    return Delegated(str(child["id"]), callee_id)


async def complete(
    pool: Pool, run: DictRow, answer: str, *, ok: bool, usage: Mapping[str, Any], worker: str
) -> None:
    """A consulted agent is done: hand its answer to the run that asked, and wake that run."""
    venue = run["venue"]
    parent = UUID(venue["parent_run"])
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("SELECT 1 FROM runs WHERE id = %s FOR UPDATE", (parent,))
        cur = await conn.execute(
            f"SELECT {RESTRICTED_RUN} AS restricted FROM runs r WHERE r.id = %s",  # noqa: S608
            (run["id"],),
        )
        row = await cur.fetchone()
        restricted = bool(row and row["restricted"]) and ok
        text = json.dumps(
            {
                "agent": run["agent_id"],
                "answer": answer,
                # What the consulted agent read decides who may hear the answer.
                "audience": "restricted" if restricted else "everyone",
            },
            indent=2,
            ensure_ascii=False,
        )
        result = {"text": text, "is_error": not ok, "restricted": restricted}
        await conn.execute(
            "UPDATE runs SET state = %s, error = %s, usage = %s, finished_at = now(), "
            "locked_by = NULL, locked_until = NULL WHERE id = %s AND locked_by = %s",
            (
                "done" if ok else "failed",
                None if ok else answer[:500],
                Jsonb(dict(usage)),
                run["id"],
                worker,
            ),
        )
        await conn.execute(
            "INSERT INTO actions (run_id, call_id, action, decision_id, result) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (run_id, call_id) DO UPDATE SET result = EXCLUDED.result",
            (parent, venue["parent_call"], ASK, venue["decision_id"], Jsonb(result)),
        )
        await audit.append(
            conn,
            "action.executed",
            principal=run["principal"],
            agent_id=run["actor_chain"][0].removeprefix("agent:"),
            run_id=parent,
            detail={
                "decision_id": venue["decision_id"],
                "action": ASK,
                "callee": run["agent_id"],
                "callee_run": str(run["id"]),
                "is_error": not ok,
                "restricted": restricted,
            },
        )
        await conn.execute(
            "UPDATE runs SET state = 'queued', attempts = 0 "
            "WHERE id = %s AND state = 'waiting_agent'",
            (parent,),
        )
