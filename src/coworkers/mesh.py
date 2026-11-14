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

With hundreds of agents the directory does not fit in a prompt, and should not. An agent is
shown the few that fit the question best and finds the others with ``agents.find``, an
action like any other. Agents are matched by words and by meaning, and the two rankings are
merged (see ``directory``). Meaning needs an embedding model; without one, or when it does
not answer, words alone are used.

A consulted agent may answer with one question instead (``QUESTION: ...``) when it lacks a
fact only the asker has. That ends its run: the asking agent answers by consulting it again,
under the same cap of four, or puts the question to the person. Nothing waits half-done.
"""

from __future__ import annotations

import json
import logging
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
from coworkers.model.embed import Embedder
from coworkers.policy import Decision, Effect, PolicyEngine, Request, team
from coworkers.store import audit
from coworkers.store.db import Pool

log = logging.getLogger("coworkers.mesh")

ASK = "agents.ask"
FIND = "agents.find"
MAX_DEPTH = 2
SHOWN = 8  # agents described to a model at once; with more, the rest are found by search
QUESTION = "QUESTION:"  # how a consulted agent's reply starts when it asks instead of answering

# Live agents a run could consult, the best match first. Two rankings, merged by reciprocal
# rank (1 / (60 + position) from each, added up): by words, where an agent that has any of
# the words is a candidate and one that has more ranks higher; and by meaning, the cosine
# between the question's vector and the agent's. An agent found both ways comes first.
_TEXT = (
    "concat_ws(' ', a.id, a.home_channel, v.manifest->>'display_name', "
    "v.manifest->>'description', jsonb_path_query_array(v.manifest, '$.skills[*].label')::text, "
    "jsonb_path_query_array(v.manifest, '$.checks[*].ask')::text)"
)
_DIRECTORY = (
    "WITH live AS (SELECT a.id, a.home_channel, v.manifest->>'description' AS description, "  # noqa: S608
    f"ts_rank(to_tsvector('english', {_TEXT}), q) AS words, "
    "cosine(i.embedding, %(vector)s::real[]) AS meaning "
    "FROM agents a JOIN agent_versions v ON v.agent_id = a.id "
    "AND v.version = a.published_version LEFT JOIN agent_index i ON i.agent_id = a.id "
    "AND i.version = a.published_version AND i.model = %(model)s, "
    "to_tsquery('english', replace(plainto_tsquery('english', %(about)s)::text, '&', '|')) q "
    "WHERE a.status = 'published' AND a.id <> %(self)s "
    "AND NOT ('agent:' || a.id = ANY(%(chain)s))), "
    "ranked AS (SELECT *, count(*) OVER () AS total, "
    "CASE WHEN words > 0 THEN rank() OVER (ORDER BY words DESC) END AS by_words, "
    "CASE WHEN meaning IS NOT NULL THEN rank() OVER (ORDER BY meaning DESC NULLS LAST) END "
    "AS by_meaning FROM live) "
    "SELECT id, home_channel, description, total, words, meaning, "
    "COALESCE(1.0 / (60 + by_words), 0) + COALESCE(1.0 / (60 + by_meaning), 0) AS score "
    "FROM ranked ORDER BY score DESC, id LIMIT %(limit)s"
)
# Live agents whose vector is missing or was made from another version or model.
_UNINDEXED = (
    "SELECT a.id, a.published_version AS version, v.manifest FROM agents a "
    "JOIN agent_versions v ON v.agent_id = a.id AND v.version = a.published_version "
    "WHERE a.status = 'published' AND NOT EXISTS (SELECT 1 FROM agent_index i WHERE "
    "i.agent_id = a.id AND i.version = a.published_version AND i.model = %s) LIMIT 200"
)


@dataclass(frozen=True)
class Delegated:
    """Another agent was asked. The answer arrives later, in the asking run's ledger."""

    run_id: str
    agent: str


@dataclass(frozen=True)
class Found:
    """Searching the directory was allowed. The worker runs the search: see ``search``."""

    decision_id: str


def found_by(agent_id: str, manifest: Mapping[str, Any]) -> str:
    """The text an agent is found by: its name, what it is for, its skills, and the
    questions its team tests it with, which are examples of what people ask it."""
    parts = [
        manifest.get("display_name") or agent_id,
        manifest.get("description") or "",
        *(skill.get("label", "") for skill in manifest.get("skills") or []),
        *(check.get("ask", "") for check in manifest.get("checks") or []),
    ]
    return "\n".join(str(part) for part in parts if part)[:2000]


async def _vector(pool: Pool, embedder: Embedder, about: str, limit: int) -> list[float] | None:
    """The question as a vector, after giving every live agent that lacks one its own.

    The index keeps itself: an agent is embedded the first time someone searches after it
    was published or changed, in the same provider call as the question. None when there
    is nothing to rank, or when the provider does not answer: words alone will do then.
    """
    if not about.strip():
        return None
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT count(*) AS n FROM agents WHERE status = 'published'")
        live = await cur.fetchone()
        if live is None or live["n"] <= limit + 1:
            return None  # the whole directory is shown anyway
        cur = await conn.execute(_UNINDEXED, (embedder.name,))
        new = await cur.fetchall()
    try:
        vectors = await embedder.embed([*(found_by(a["id"], a["manifest"]) for a in new), about])
    except Exception:  # noqa: BLE001 - finding an agent must not fail a run
        log.warning("embedding failed; the directory is matched by words only", exc_info=True)
        return None
    async with pool.connection() as conn:
        for agent, vector in zip(new, vectors, strict=False):
            await conn.execute(
                "INSERT INTO agent_index (agent_id, version, model, embedding) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (agent_id) DO UPDATE SET "
                "version = EXCLUDED.version, model = EXCLUDED.model, "
                "embedding = EXCLUDED.embedding",
                (agent["id"], agent["version"], embedder.name, vector),
            )
    return vectors[-1]


async def directory(
    pool: Pool,
    run: Mapping[str, Any],
    about: str,
    *,
    limit: int = SHOWN,
    embedder: Embedder | None = None,
) -> tuple[list[DictRow], int]:
    """The live agents this run could consult, best match for ``about`` first (then by
    name), and how many there are in all. Never the agent itself or one that is waiting on
    it: those could not be consulted anyway."""
    vector = await _vector(pool, embedder, about, limit) if embedder else None
    async with pool.connection() as conn:
        cur = await conn.execute(
            _DIRECTORY,
            {
                "about": about[:2000],
                "vector": vector,
                "model": embedder.name if embedder else "",
                "self": run["agent_id"],
                "chain": list(run["actor_chain"]),
                "limit": limit,
            },
        )
        rows = await cur.fetchall()
    return rows, (rows[0]["total"] if rows else 0)


async def search(pool: Pool, run_id: UUID, query: str, embedder: Embedder | None) -> str:
    """What ``agents.find`` returns: the agents that match, as a result the model reads."""
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT agent_id, actor_chain FROM runs WHERE id = %s", (run_id,))
        run = await cur.fetchone()
    assert run is not None
    rows, total = await directory(pool, run, query, embedder=embedder)
    matches = [
        {"agent": r["id"], "channel": r["home_channel"], "description": r["description"] or ""}
        for r in rows
        if r["words"] > 0 or r["meaning"] is not None
    ]
    found: dict[str, Any] = {"agents": matches, "searched": total}
    if not matches:
        found["note"] = "No agent matches these words. Try other words, or say that none fits."
    elif rows[0]["meaning"] is not None:
        found["note"] = "The closest first. If none of them is for this, say that none fits."
    # Every employee can open the directory in the console, so it restricts no answer.
    return json.dumps({**found, "audience": "everyone"}, indent=2)


async def _decide(
    conn: AsyncConnection[DictRow],
    engine: PolicyEngine,
    run: Mapping[str, Any],
    action: str,
    resource_id: str,
    *,
    active: bool,
    call_id: str,
    facts: Mapping[str, Any] | None = None,
    detail: Mapping[str, Any] | None = None,
) -> tuple[Decision, UUID]:
    """Policy decides an action on the mesh, and the decision goes on the record."""
    decision = engine.decide(
        Request(
            agent=run["agent_id"],
            action=action,
            resource_type="Agent",
            resource_id=resource_id,
            context={
                "venue_restricted": bool(run["venue"].get("restricted", True)),
                "data_class": "internal",
                "agent_active": active,
                "grant_active": True,  # the mesh is open; what the callee may read is its own
                "delegated": bool(run["actor_chain"]),
                "writes": False,
                **(facts or {}),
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
            "action": action,
            **(detail or {}),
            "effect": decision.effect,
            "policies": list(decision.policies),
            "call_id": call_id,
        },
    )
    telemetry.decisions.add(1, {"action": action, "effect": decision.effect.value})
    trace.get_current_span().set_attributes(
        {
            "coworkers.action": action,
            "coworkers.decision.id": str(decision_id),
            "coworkers.decision.effect": decision.effect.value,
            "coworkers.decision.policies": list(decision.policies),
        }
    )
    return decision, decision_id


async def find(
    conn: AsyncConnection[DictRow],
    engine: PolicyEngine,
    run: DictRow,
    *,
    active: bool,
    call_id: str,
    arguments: Mapping[str, Any],
) -> Found | str:
    """Decide whether this run may search the directory. Returns why not, if not."""
    decision, decision_id = await _decide(
        conn, engine, run, FIND, "directory", active=active, call_id=call_id
    )
    return Found(str(decision_id)) if decision.effect is Effect.ALLOW else decision.reason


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
    decision, decision_id = await _decide(
        conn,
        engine,
        run,
        ASK,
        callee_id,
        active=active,
        call_id=call_id,
        facts={
            "callee_active": bool(callee) and callee["status"] == "published",
            "delegation_depth": len(run["actor_chain"]),
            "delegation_cycle": f"agent:{callee_id}" in chain,
            "delegations_used": used["n"],
        },
        detail={"callee": callee_id},
    )
    trace.get_current_span().set_attributes(
        {"coworkers.mesh.callee": callee_id, "coworkers.mesh.depth": len(run["actor_chain"])}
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
        agent, said = run["agent_id"], answer.strip()
        asks_back = ok and said.upper().startswith(QUESTION)
        reply = (
            {
                "question": said[len(QUESTION) :].strip(),
                "note": f"{agent} needs this to answer. If you know it, consult {agent} again "
                "with the full question and this fact. If you do not, put the question to "
                f"{run['principal']}.",
            }
            if asks_back
            else {"answer": answer}
        )
        # What the consulted agent read decides who may hear its answer, or its question.
        audience = "restricted" if restricted else "everyone"
        text = json.dumps(
            {"agent": agent, **reply, "audience": audience}, indent=2, ensure_ascii=False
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
                "asked_back": asks_back,
                "is_error": not ok,
                "restricted": restricted,
            },
        )
        await conn.execute(
            "UPDATE runs SET state = 'queued', attempts = 0 "
            "WHERE id = %s AND state = 'waiting_agent'",
            (parent,),
        )
