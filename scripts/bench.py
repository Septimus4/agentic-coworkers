"""Load benchmark: ``uv run python scripts/bench.py --runs 200 --label "2 workers x 4"``.

Queues N runs of the on-call agent ("who owns billing?") and measures how the platform works
through them: throughput, how long a run waits for a worker, and how long a worker spends on
it. Every run goes the whole way: claim, policy decision, token, connector, Gitea, and back.

Run it against workers started with the stand-in model, so the numbers are about the platform
and not about a provider::

    MODEL_DEFAULT=scripted SCRIPTED_DELAY_MS=1500 WORKER_CONCURRENCY=4 \\
        scripts/compose.sh up -d --scale worker=2 worker

``SCRIPTED_DELAY_MS`` is the latency the stand-in simulates per model call (a run makes two).
The runs are queued directly, bypassing chat, and are deleted afterwards.
"""

from __future__ import annotations

import argparse
import json
import time
from typing import Any
from uuid import uuid4

from sqlalchemy import Float, cast, create_engine, delete, extract, func, select
from sqlalchemy.dialects.postgresql import insert

from coworkers.config import get_settings
from coworkers.store.db import driver_url
from coworkers.store.tables import agents, outbox, runs

QUESTION = "who owns billing?"


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def main() -> None:
    parser = argparse.ArgumentParser(description="Load benchmark for the run pipeline")
    parser.add_argument("--runs", type=int, default=200)
    parser.add_argument("--label", default="")
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()

    engine = create_engine(
        driver_url(get_settings().secret("database_url")), isolation_level="AUTOCOMMIT"
    )
    batch = uuid4().hex[:8]
    in_batch = runs.c.venue["batch"].astext == batch

    def seconds(value: Any) -> Any:
        return cast(extract("epoch", value), Float)

    with engine.connect() as db:
        version = db.scalar(select(agents.c.published_version).where(agents.c.id == "eng-oncall"))
        venue = {"surface": "bench", "restricted": False, "batch": batch}
        db.execute(
            insert(runs),
            [
                {
                    "agent_id": "eng-oncall",
                    "agent_version": version,
                    "event_key": f"bench:{batch}:{n}",
                    "principal": "lee.kowalski",
                    "venue": venue,
                    "input": {"text": QUESTION},
                }
                for n in range(args.runs)
            ],
        )
        unfinished = (
            select(func.count())
            .select_from(runs)
            .where(in_batch, runs.c.state.not_in(("done", "failed")))
        )
        started = time.monotonic()
        while time.monotonic() - started < args.timeout:
            if db.scalar(unfinished) == 0:
                break
            time.sleep(0.5)

        timings = select(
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
        db.execute(delete(runs).where(in_batch))
    engine.dispose()

    done = [r for r in rows if r["state"] == "done"]
    wall = max(r["finished"] for r in rows) - min(r["created"] for r in rows) if rows else 0.0
    waited, worked = [float(r["waited"]) for r in done], [float(r["worked"]) for r in done]
    result = {
        "label": args.label,
        "runs": args.runs,
        "done": len(done),
        "correct_answers": answered,
        "seconds": round(wall, 1),
        "runs_per_second": round(len(done) / wall, 2) if wall else 0,
        "wait_p50": round(percentile(waited, 0.5), 2) if waited else None,
        "wait_p95": round(percentile(waited, 0.95), 2) if waited else None,
        "work_p50": round(percentile(worked, 0.5), 2) if worked else None,
        "work_p95": round(percentile(worked, 0.95), 2) if worked else None,
    }
    print(json.dumps(result))


if __name__ == "__main__":
    main()
