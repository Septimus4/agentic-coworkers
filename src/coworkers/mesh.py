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
from sqlalchemy import (
    Float,
    Text,
    and_,
    case,
    cast,
    exists,
    func,
    literal,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONPATH, REAL, insert

from coworkers import telemetry
from coworkers.audience import restricted as restricted_run
from coworkers.model.embed import Embedder
from coworkers.policy import Decision, Effect, PolicyEngine, Request, team
from coworkers.store import audit
from coworkers.store.db import Conn, Pool, Row, fetch_all, fetch_one
from coworkers.store.tables import actions, agent_index, agent_versions, agents, runs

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
def _directory(
    about: str, vector: list[float] | None, model: str, caller: str, chain: list[str], limit: int
) -> Any:
    def listed(path: str) -> Any:
        return cast(
            func.jsonb_path_query_array(agent_versions.c.manifest, cast(path, JSONPATH)), Text
        )

    manifest = agent_versions.c.manifest
    words_of = func.concat_ws(
        " ",
        agents.c.id,
        agents.c.home_channel,
        manifest["display_name"].astext,
        manifest["description"].astext,
        listed("$.skills[*].label"),
        listed("$.checks[*].ask"),
    )
    # Any of the words, not all of them: plainto_tsquery joins them with '&'.
    any_word = func.to_tsquery(
        "english", func.replace(cast(func.plainto_tsquery("english", about), Text), "&", "|")
    )
    live = (
        select(
            agents.c.id,
            agents.c.home_channel,
            manifest["description"].astext.label("description"),
            func.ts_rank(func.to_tsvector("english", words_of), any_word).label("words"),
            func.cosine(agent_index.c.embedding, cast(vector, ARRAY(REAL)), type_=Float).label(
                "meaning"
            ),
        )
        .select_from(
            agents.join(
                agent_versions,
                and_(
                    agent_versions.c.agent_id == agents.c.id,
                    agent_versions.c.version == agents.c.published_version,
                ),
            ).outerjoin(
                agent_index,
                and_(
                    agent_index.c.agent_id == agents.c.id,
                    agent_index.c.version == agents.c.published_version,
                    agent_index.c.model == model,
                ),
            )
        )
        .where(
            agents.c.status == "published",
            agents.c.id != caller,
            (literal("agent:", Text) + agents.c.id).not_in(chain),
        )
        .cte("live")
    )
    ranked = select(
        live,
        func.count().over().label("total"),
        case((live.c.words > 0, func.rank().over(order_by=live.c.words.desc()))).label("by_words"),
        case(
            (
                live.c.meaning.is_not(None),
                func.rank().over(order_by=live.c.meaning.desc().nulls_last()),
            )
        ).label("by_meaning"),
    ).cte("ranked")
    score = func.coalesce(literal(1.0) / (60 + ranked.c.by_words), 0) + func.coalesce(
        literal(1.0) / (60 + ranked.c.by_meaning), 0
    )
    return (
        select(
            ranked.c.id,
            ranked.c.home_channel,
            ranked.c.description,
            ranked.c.total,
            ranked.c.words,
            ranked.c.meaning,
            score.label("score"),
        )
        .order_by(score.desc(), ranked.c.id)
        .limit(limit)
    )


def _unindexed(model: str) -> Any:
    """Live agents whose vector is missing or was made from another version or model."""
    indexed = exists().where(
        agent_index.c.agent_id == agents.c.id,
        agent_index.c.version == agents.c.published_version,
        agent_index.c.model == model,
    )
    return (
        select(
            agents.c.id,
            agents.c.published_version.label("version"),
            agent_versions.c.manifest,
        )
        .join(
            agent_versions,
            and_(
                agent_versions.c.agent_id == agents.c.id,
                agent_versions.c.version == agents.c.published_version,
            ),
        )
        .where(agents.c.status == "published", ~indexed)
        .limit(200)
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
    async with pool.begin() as conn:
        live = await conn.scalar(
            select(func.count()).select_from(agents).where(agents.c.status == "published")
        )
        if (live or 0) <= limit + 1:
            return None  # the whole directory is shown anyway
        new = await fetch_all(conn, _unindexed(embedder.name))
    try:
        vectors = await embedder.embed([*(found_by(a["id"], a["manifest"]) for a in new), about])
    except Exception:  # noqa: BLE001 - finding an agent must not fail a run
        log.warning("embedding failed; the directory is matched by words only", exc_info=True)
        return None
    rows = [
        {
            "agent_id": agent["id"],
            "version": agent["version"],
            "model": embedder.name,
            "embedding": vector,
        }
        for agent, vector in zip(new, vectors, strict=False)
    ]
    if rows:
        index = insert(agent_index)
        index = index.on_conflict_do_update(
            index_elements=[agent_index.c.agent_id],
            set_={
                "version": index.excluded.version,
                "model": index.excluded.model,
                "embedding": index.excluded.embedding,
            },
        )
        async with pool.begin() as conn:
            await conn.execute(index, rows)
    return vectors[-1]


async def directory(
    pool: Pool,
    run: Mapping[str, Any],
    about: str,
    *,
    limit: int = SHOWN,
    embedder: Embedder | None = None,
) -> tuple[list[Row], int]:
    """The live agents this run could consult, best match for ``about`` first (then by
    name), and how many there are in all. Never the agent itself or one that is waiting on
    it: those could not be consulted anyway."""
    vector = await _vector(pool, embedder, about, limit) if embedder else None
    stmt = _directory(
        about[:2000],
        vector,
        embedder.name if embedder else "",
        run["agent_id"],
        list(run["actor_chain"]),
        limit,
    )
    async with pool.begin() as conn:
        rows = await fetch_all(conn, stmt)
    return rows, (rows[0]["total"] if rows else 0)


async def search(pool: Pool, run_id: UUID, query: str, embedder: Embedder | None) -> str:
    """What ``agents.find`` returns: the agents that match, as a result the model reads."""
    async with pool.begin() as conn:
        run = await fetch_one(
            conn, select(runs.c.agent_id, runs.c.actor_chain).where(runs.c.id == run_id)
        )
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
    conn: Conn,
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
    conn: Conn,
    engine: PolicyEngine,
    run: Row,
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
    conn: Conn,
    engine: PolicyEngine,
    run: Row,
    *,
    active: bool,
    call_id: str,
    arguments: Mapping[str, Any],
) -> Delegated | str:
    """Decide and start a consultation. Returns the child run, or why it was refused."""
    callee_id = str(arguments.get("agent", "")).lstrip("@").strip()
    question = str(arguments.get("question", "")).strip()
    event_key = f"ask:{run['id']}:{call_id}"
    existing = await conn.scalar(select(runs.c.id).where(runs.c.event_key == event_key))
    if existing is not None:
        return Delegated(str(existing), callee_id)  # asked already; still waiting
    if not question:
        return "agents.ask needs a question"

    callee = await fetch_one(
        conn,
        select(agents.c.status, agents.c.published_version).where(agents.c.id == callee_id),
    )
    root = run["venue"].get("root_run") or str(run["id"])
    used = await conn.scalar(
        select(func.count()).select_from(runs).where(runs.c.venue["root_run"].astext == root)
    )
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
            "delegations_used": used or 0,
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
    child = await conn.scalar(
        runs.insert()
        .values(
            agent_id=callee_id,
            agent_version=callee["published_version"],
            event_key=event_key,
            principal=run["principal"],  # still the person: the callee acts for them
            actor_chain=chain,
            venue=venue,
            input={"text": question, "asked_by": run["agent_id"]},
            trace_context=telemetry.carrier(),
        )
        .returning(runs.c.id)
    )
    assert child is not None
    return Delegated(str(child), callee_id)


async def complete(
    pool: Pool, run: Row, answer: str, *, ok: bool, usage: Mapping[str, Any], worker: str
) -> None:
    """A consulted agent is done: hand its answer to the run that asked, and wake that run."""
    venue = run["venue"]
    parent = UUID(venue["parent_run"])
    async with pool.begin() as conn:
        await conn.execute(select(runs.c.id).where(runs.c.id == parent).with_for_update())
        read_restricted = await conn.scalar(
            select(restricted_run(runs)).where(runs.c.id == run["id"])
        )
        restricted = bool(read_restricted) and ok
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
            update(runs)
            .where(runs.c.id == run["id"], runs.c.locked_by == worker)
            .values(
                state="done" if ok else "failed",
                error=None if ok else answer[:500],
                usage=dict(usage),
                finished_at=func.now(),
                locked_by=None,
                locked_until=None,
            )
        )
        ledger = insert(actions).values(
            run_id=parent,
            call_id=venue["parent_call"],
            action=ASK,
            decision_id=UUID(venue["decision_id"]),
            result=result,
        )
        await conn.execute(
            ledger.on_conflict_do_update(
                index_elements=[actions.c.run_id, actions.c.call_id],
                set_={"result": ledger.excluded.result},
            )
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
            update(runs)
            .where(runs.c.id == parent, runs.c.state == "waiting_agent")
            .values(state="queued", attempts=0)
        )
