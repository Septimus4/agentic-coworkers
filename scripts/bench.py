"""Load benchmark: ``uv run python scripts/bench.py --runs 200 --label "2 workers x 4"``.

Queues runs that ask "who owns billing?" and measures how the platform works through them:
throughput, how long a run waits for a worker, how long a worker spends on it, and which
container is busiest while it does. Every run goes the whole way: claim, directory, policy
decision, token, MCP call to the code connector, Gitea as the asker, and back.

Run it against workers started with the stand-in model, so the numbers are about the platform
and not about a provider::

    MODEL_DEFAULT=scripted SCRIPTED_DELAY_MS=1500 WORKER_CONCURRENCY=4 \\
        scripts/compose.sh up -d --scale worker=2 worker

``SCRIPTED_DELAY_MS`` is the latency the stand-in simulates per model call (a run makes two).

Shapes of load, for a company of thousands of people in hundreds of teams:

- ``--agents N`` spreads the runs over N agents (the on-call agent and N-1 copies of it, each
  its own team's, with the same access). Every run's directory then lists them all.
- ``--hot F`` sends the fraction F of the runs to one agent: a busy team next to quiet ones.
  The wait is reported for both, which shows whether the per-agent cap keeps it fair.
- ``--rate R`` queues R runs per second instead of all at once, so the wait is what a person
  would see at that arrival rate rather than the time a backlog takes to drain.
- ``--seed-history N`` adds N finished runs from a past year, spread over 3,000 people, and
  exits; ``--drop-history`` removes them. Runs are the table that grows; the audit log is
  not seeded, because a fake event would break its hash chain.

The runs are queued directly, bypassing chat, and are deleted afterwards with the copied
agents, which are marked so that the provisioner never gives them a chat identity. Their
audit events stay: the log is append-only.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import threading
import time
from collections import defaultdict
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    Connection,
    Float,
    Text,
    cast,
    column,
    create_engine,
    delete,
    extract,
    func,
    literal,
    select,
    table,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.dialects.postgresql import array as pg_array

from coworkers.config import get_settings
from coworkers.store.db import driver_url
from coworkers.store.tables import agent_index, agent_versions, agents, grants, outbox, runs

QUESTION = "who owns billing?"
HOT = "eng-oncall"
COPY = "bench-"  # prefix of the copied agents
NOT_IN_CHAT = "benchmark agent: no chat identity"  # the provisioner skips agents with an error
DAY_SECONDS = 86_400


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))], 2)


# --- Agents for many teams ------------------------------------------------------------------------


def add_agents(db: Connection, count: int) -> list[str]:
    """The hot agent plus ``count - 1`` copies of it, each in a team of its own."""
    version = db.scalar(select(agents.c.published_version).where(agents.c.id == HOT))
    manifest: dict[str, Any] | None = db.scalar(
        select(agent_versions.c.manifest).where(
            agent_versions.c.agent_id == HOT, agent_versions.c.version == version
        )
    )
    assert manifest is not None, f"{HOT} has no published version"
    access = db.execute(
        select(grants.c.source_id).where(
            grants.c.agent_id == HOT,
            grants.c.action.is_(None),
            grants.c.approved_by.is_not(None),
            grants.c.revoked_at.is_(None),
        )
    ).scalars()
    sources = sorted(set(access))
    ids = [f"{COPY}{n:03d}" for n in range(1, count)]
    if not ids:
        return [HOT]
    db.execute(
        insert(agents),
        [
            {
                "id": agent,
                "home_channel": f"team-{agent}",
                "sponsor": "lee.kowalski",
                "status": "published",
                "published_version": 1,
                "provision_error": NOT_IN_CHAT,
            }
            for agent in ids
        ],
    )
    db.execute(
        insert(agent_versions),
        [
            {
                "agent_id": agent,
                "version": 1,
                "manifest": {**manifest, "id": agent, "home_channel": f"team-{agent}"},
                "created_by": "lee.kowalski",
                "approved_by": "platform-bootstrap",
            }
            for agent in ids
        ],
    )
    db.execute(
        insert(grants),
        [
            {
                "agent_id": agent,
                "source_id": source,
                "requested_by": "lee.kowalski",
                "approved_by": "platform-bootstrap",
            }
            for agent in ids
            for source in sources
        ],
    )
    return [HOT, *ids]


def remove_agents(db: Connection) -> None:
    copies = agents.c.id.startswith(COPY)
    copied = select(agents.c.id).where(copies)
    db.execute(delete(runs).where(runs.c.agent_id.in_(copied)))
    for t in (grants, agent_index, agent_versions):
        db.execute(delete(t).where(t.c.agent_id.in_(copied)))
    db.execute(delete(agents).where(copies))


# --- A year of history ----------------------------------------------------------------------------


def seed_history(db: Connection, count: int) -> None:
    """``count`` finished runs over the past year, from 3,000 people, for the seeded agents."""
    n = func.generate_series(1, count).column_valued("n")
    seeded = sorted(
        db.execute(select(agents.c.id).where(agents.c.provision_error.is_(None))).scalars()
    )
    names = pg_array([literal(a, Text) for a in seeded])
    created = func.now() - func.make_interval(0, 0, 0, 0, 0, 0, n % (365 * DAY_SECONDS))
    rows = select(
        names[1 + n % len(seeded)],
        literal(1),
        func.concat(f"history:{uuid4().hex[:8]}:", n),  # unique per seeding, so seeds add up
        func.concat("person-", n % 3000),
        cast(literal('{"surface": "mattermost", "history": true}'), JSONB),
        cast(literal(json.dumps({"text": QUESTION})), JSONB),
        literal("done"),
        created,
        created + func.make_interval(0, 0, 0, 0, 0, 0, 3),
        created,
    )
    columns = [
        "agent_id",
        "agent_version",
        "event_key",
        "principal",
        "venue",
        "input",
        "state",
        "created_at",
        "finished_at",
        "started_at",
    ]
    db.execute(insert(runs).from_select(columns, rows))


def drop_history(db: Connection) -> int:
    return db.execute(delete(runs).where(runs.c.venue.has_key("history"))).rowcount


# --- What the containers did ----------------------------------------------------------------------


class Containers:
    """Samples ``docker stats`` while the benchmark runs: CPU per service, workers summed."""

    def __init__(self) -> None:
        self.samples: dict[str, list[float]] = defaultdict(list)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._sample, daemon=True)

    def __enter__(self) -> Containers:
        if shutil.which("docker"):
            self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=10)

    def _sample(self) -> None:
        while not self._stop.is_set():
            out = subprocess.run(  # noqa: S603 - a fixed command, no input from anywhere
                ["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.CPUPerc}}"],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,
            ).stdout
            per_service: dict[str, float] = defaultdict(float)
            for line in out.splitlines():
                name, _, cpu = line.partition("\t")
                if not name.startswith("takehome-") or not cpu.endswith("%"):
                    continue
                service = name.removeprefix("takehome-").rsplit("-", 1)[0]
                per_service[service] += float(cpu.rstrip("%"))
            for service, cpu in per_service.items():
                self.samples[service].append(cpu)

    def busiest(self, top: int = 6) -> dict[str, dict[str, int]]:
        """Mean and peak CPU per service, in percent of one core, busiest first."""
        summary = {
            s: {"mean": round(sum(v) / len(v)), "peak": round(max(v))}
            for s, v in self.samples.items()
            if v
        }
        return dict(sorted(summary.items(), key=lambda kv: -kv[1]["mean"])[:top])


# --- The run --------------------------------------------------------------------------------------


def queue_runs(
    db: Connection, batch: str, targets: list[str], count: int, rate: float, hot: float
) -> None:
    """Queue ``count`` runs, all at once or ``rate`` per second, spread over ``targets``."""
    version = 1
    hot_version = db.scalar(select(agents.c.published_version).where(agents.c.id == HOT))
    others = targets[1:] or targets

    def run(n: int) -> dict[str, Any]:
        # The first ``hot`` share of every hundred goes to the hot agent, the rest in turn.
        to_hot = len(targets) == 1 or (n % 100) < hot * 100
        agent = HOT if to_hot else others[n % len(others)]
        return {
            "agent_id": agent,
            "agent_version": hot_version if agent == HOT else version,
            "event_key": f"bench:{batch}:{n}",
            "principal": "lee.kowalski",
            "venue": {"surface": "bench", "restricted": False, "batch": batch},
            "input": {"text": QUESTION},
        }

    if rate <= 0:
        db.execute(insert(runs), [run(n) for n in range(count)])
        return
    started, sent = time.monotonic(), 0
    while sent < count:
        due = min(count, int((time.monotonic() - started) * rate) + 1)
        if due > sent:
            db.execute(insert(runs), [run(n) for n in range(sent, due)])
            sent = due
        time.sleep(0.05)


def connections(db: Connection) -> int:
    activity = table("pg_stat_activity", column("datname"))
    found = select(func.count()).select_from(activity).where(activity.c.datname == "coworkers")
    return db.scalar(found) or 0


def measure(args: argparse.Namespace, db: Connection) -> dict[str, Any]:
    batch = uuid4().hex[:8]
    in_batch = runs.c.venue["batch"].astext == batch
    targets = add_agents(db, args.agents)
    peak_connections = 0
    try:
        with Containers() as containers:
            feeder = threading.Thread(
                target=lambda: _feed(args, batch, targets), name="feeder", daemon=True
            )
            started = time.monotonic()
            feeder.start()
            # Only queued and running runs are looked at, through their partial index: with a
            # year of history, a scan of the whole table twice a second would be the load.
            unfinished = select(func.count()).where(
                runs.c.state.in_(("queued", "running")), in_batch
            )
            while time.monotonic() - started < args.timeout:
                time.sleep(0.5)
                peak_connections = max(peak_connections, connections(db))
                if not feeder.is_alive() and db.scalar(unfinished) == 0:
                    break
            feeder.join(timeout=1)

        def seconds(value: Any) -> Any:
            return cast(extract("epoch", value), Float)

        timings = select(
            runs.c.agent_id,
            runs.c.state,
            seconds(runs.c.started_at - runs.c.created_at).label("waited"),
            seconds(runs.c.finished_at - runs.c.started_at).label("worked"),
            seconds(runs.c.finished_at).label("finished"),
            seconds(runs.c.created_at).label("created"),
        ).where(in_batch, runs.c.finished_at.is_not(None))
        rows = [dict(r) for r in db.execute(timings).mappings()]
        answered = db.scalar(
            select(func.count())
            .select_from(outbox.join(runs, runs.c.id == outbox.c.run_id))
            .where(in_batch, outbox.c.payload["text"].astext.contains("team-eng-billing"))
        )
        history = db.scalar(select(func.count()).where(runs.c.venue.has_key("history")))
    finally:
        db.execute(delete(runs).where(in_batch))
        remove_agents(db)

    done = [r for r in rows if r["state"] == "done"]
    wall = max(r["finished"] for r in rows) - min(r["created"] for r in rows) if rows else 0.0

    def waits(group: list[dict[str, Any]]) -> dict[str, float | None]:
        values = [float(r["waited"]) for r in group]
        return {"p50": percentile(values, 0.5), "p95": percentile(values, 0.95)}

    worked = [float(r["worked"]) for r in done]
    result: dict[str, Any] = {
        "label": args.label,
        "runs": args.runs,
        "agents": len(targets),
        "rate": args.rate or "all at once",
        "history_runs": history,
        "done": len(done),
        "correct_answers": answered,
        "seconds": round(wall, 1),
        "runs_per_second": round(len(done) / wall, 2) if wall else 0,
        "work_p50": percentile(worked, 0.5),
        "work_p95": percentile(worked, 0.95),
        "wait": waits(done),
        "db_connections_peak": peak_connections,
        "cpu_percent": containers.busiest(),
    }
    if args.hot and len(targets) > 1:
        result["hot_share"] = args.hot
        result["wait_hot"] = waits([r for r in done if r["agent_id"] == HOT])
        result["wait_others"] = waits([r for r in done if r["agent_id"] != HOT])
    return result


def _feed(args: argparse.Namespace, batch: str, targets: list[str]) -> None:
    engine = create_engine(_url(), isolation_level="AUTOCOMMIT")
    with engine.connect() as db:
        queue_runs(db, batch, targets, args.runs, args.rate, args.hot)
    engine.dispose()


def _url() -> str:
    return driver_url(get_settings().secret("database_url"))


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--runs", type=int, default=100)
    parser.add_argument("--label", default="")
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--agents", type=int, default=1, help="spread runs over this many agents")
    parser.add_argument("--hot", type=float, default=0.0, help="share of runs for one agent")
    parser.add_argument("--rate", type=float, default=0.0, help="runs queued per second")
    parser.add_argument("--seed-history", type=int, default=0, metavar="N")
    parser.add_argument("--drop-history", action="store_true")
    args = parser.parse_args()

    engine = create_engine(_url(), isolation_level="AUTOCOMMIT")
    with engine.connect() as db:
        if args.drop_history:
            print(json.dumps({"history_runs_removed": drop_history(db)}))
        elif args.seed_history:
            started = time.monotonic()
            seed_history(db, args.seed_history)
            # Fresh statistics, so the planner sees the table as it now is. Maintenance has no
            # query-builder form.
            db.exec_driver_sql("ANALYZE runs")
            print(
                json.dumps(
                    {
                        "history_runs_added": args.seed_history,
                        "seconds": round(time.monotonic() - started, 1),
                    }
                )
            )
        else:
            remove_agents(db)  # copies left by an interrupted run
            print(json.dumps(measure(args, db)))
    engine.dispose()


if __name__ == "__main__":
    main()
