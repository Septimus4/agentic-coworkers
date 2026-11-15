"""Checks: an agent version's own tests, and the gate on publishing it.

A check is a question and what the record must show once the agent has dealt with it::

    who owns billing? | uses code.owners; private
    open a ticket for a slow export | asks tickets.create; never tickets.close

Checks are part of a version, so changing them is reviewed like any other change. A team
member starts them from the console: each becomes a run of that version, as that person,
against the real systems, in which nothing is changed (the token service decides every write
and performs none). A version that has checks is published only when the latest run of every
one passed.

Two limits are deliberate. The vocabulary is about what the agent did, never what it said:
that is the part of a run its team may see anyway, so a result tells teammates nothing that
was read in the runner's name. And nobody reports an outcome: it is computed from the audit
log each time it is shown.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import Integer, cast, func, select
from sqlalchemy.dialects.postgresql import distinct_on

from coworkers import telemetry
from coworkers.audience import restricted
from coworkers.store import queue
from coworkers.store.db import Pool, fetch_all
from coworkers.store.tables import audit_events, runs

MAX_CHECKS = 8
VENUE = {"surface": "console", "sandbox": True, "restricted": False}

Outcome = Literal["not run", "running", "passed", "failed"]


@dataclass(frozen=True)
class Check:
    ask: str
    expect: tuple[str, ...]


@dataclass(frozen=True)
class Seen:
    """What the record shows of one run, without its content."""

    decisions: tuple[tuple[str, str], ...]  # (action, effect), in the order they were decided
    private: bool


@dataclass(frozen=True)
class Result:
    check: Check
    outcome: Outcome
    expectations: tuple[tuple[str, bool | None], ...]  # None until the run has finished
    seen: Seen | None = None
    run_id: UUID | None = None
    by: str | None = None
    at: datetime | None = None


@dataclass(frozen=True)
class Report:
    version: int
    results: tuple[Result, ...]

    @property
    def passed(self) -> bool:
        """Nothing stands in the way of publishing: every check passed, or there are none."""
        return all(r.outcome == "passed" for r in self.results)

    @property
    def running(self) -> bool:
        return any(r.outcome == "running" for r in self.results)

    def count(self, outcome: Outcome) -> int:
        return sum(r.outcome == outcome for r in self.results)


def checks_of(manifest: Mapping[str, Any]) -> list[Check]:
    out = []
    for raw in manifest.get("checks") or []:
        ask = str(raw.get("ask", "")).strip()
        if ask:
            out.append(Check(ask, tuple(str(e).strip() for e in raw.get("expect") or [])))
    return out[:MAX_CHECKS]


def parse_lines(text: str) -> list[dict[str, Any]]:
    """The console's one-line form: ``question | expectation; expectation``."""
    checks = []
    for line in text.splitlines():
        ask, _, expect = line.partition("|")
        if ask.strip():
            wanted = [" ".join(e.split())[:80] for e in expect.split(";") if e.strip()]
            checks.append({"ask": ask.strip()[:500], "expect": wanted[:6]})
    return checks[:MAX_CHECKS]


def as_lines(manifest: Mapping[str, Any]) -> str:
    return "\n".join(f"{c.ask} | {'; '.join(c.expect)}" for c in checks_of(manifest))


def holds(expectation: str, seen: Seen) -> bool:
    """One expectation against the record. Anything not understood fails: a typo must not
    turn a check into one that always passes."""
    word, _, action = expectation.partition(" ")
    effects = {effect for name, effect in seen.decisions if name == action}
    match word, bool(action):
        case "uses", True:  # policy allowed it
            return "allow" in effects
        case "asks", True:  # policy left it to a person
            return "ask" in effects
        case "never", True:  # it did not even try
            return not effects
        case "private", False:  # what it read keeps the answer from the room
            return seen.private
    return False


def grade(
    check: Check, state: str, seen: Seen
) -> tuple[Outcome, tuple[tuple[str, bool | None], ...]]:
    if state not in ("done", "failed"):
        return "running", tuple((e, None) for e in check.expect)
    held = tuple((e, holds(e, seen)) for e in check.expect)
    ok = state == "done" and all(passed for _, passed in held)
    return ("passed" if ok else "failed"), held


def _latest(agent_id: str, version: int) -> Any:
    """The latest run of each check of one version, with what the audit log says it did."""
    slot = cast(runs.c.venue["check"].astext, Integer)
    detail = audit_events.c.detail
    decisions = (
        select(detail["action"].astext + " " + detail["effect"].astext)
        .where(audit_events.c.run_id == runs.c.id, audit_events.c.kind == "decision")
        .order_by(audit_events.c.seq)
        .scalar_subquery()
    )
    return (
        select(
            runs.c.id,
            runs.c.principal,
            runs.c.state,
            runs.c.created_at,
            slot.label("slot"),
            restricted(runs).label("private"),
            func.array(decisions).label("decisions"),
        )
        .ext(distinct_on(slot))
        .where(
            runs.c.agent_id == agent_id,
            runs.c.agent_version == version,
            runs.c.venue.has_key("check"),
        )
        .order_by(slot, runs.c.created_at.desc())
    )


async def report(pool: Pool, agent_id: str, version: int, manifest: Mapping[str, Any]) -> Report:
    async with pool.begin() as conn:
        latest = {row["slot"]: row for row in await fetch_all(conn, _latest(agent_id, version))}
    results = []
    for position, check in enumerate(checks_of(manifest)):
        run = latest.get(position)
        if run is None:
            results.append(Result(check, "not run", tuple((e, None) for e in check.expect)))
            continue
        decided = tuple((a, e) for a, _, e in (d.partition(" ") for d in run["decisions"]))
        seen = Seen(decided, bool(run["private"]))
        outcome, held = grade(check, run["state"], seen)
        results.append(
            Result(check, outcome, held, seen, run["id"], run["principal"], run["created_at"])
        )
    return Report(version, tuple(results))


async def start(
    pool: Pool, *, agent_id: str, version: int, manifest: Mapping[str, Any], user: str
) -> int:
    """Queue one run per check, as the person who asked for them."""
    batch = uuid4()
    found = checks_of(manifest)
    for position, check in enumerate(found):
        with telemetry.tracer.start_as_current_span(
            "console.check",
            attributes={"gen_ai.agent.name": agent_id, "coworkers.surface": "console"},
        ) as span:
            run_id = await queue.enqueue(
                pool,
                agent_id=agent_id,
                agent_version=version,
                event_key=f"check:{batch}:{position}",
                principal=user,
                venue={**VENUE, "check": position},
                input={"text": check.ask},
                trace_context=telemetry.carrier(),
            )
            span.set_attribute("coworkers.run.id", str(run_id))
    return len(found)
