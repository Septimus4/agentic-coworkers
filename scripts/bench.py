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

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from coworkers.config import get_settings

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

    db: Any = psycopg.connect(get_settings().secret("database_url"), autocommit=True)
    db.row_factory = dict_row
    batch = uuid4().hex[:8]
    version = db.execute("SELECT published_version FROM agents WHERE id = 'eng-oncall'").fetchone()[
        "published_version"
    ]
    venue = Jsonb({"surface": "bench", "restricted": False, "batch": batch})
    with db.cursor() as cur:
        cur.executemany(
            "INSERT INTO runs (agent_id, agent_version, event_key, principal, venue, input) "
            "VALUES ('eng-oncall', %s, %s, 'lee.kowalski', %s, %s)",
            [
                (version, f"bench:{batch}:{n}", venue, Jsonb({"text": QUESTION}))
                for n in range(args.runs)
            ],
        )
    started = time.monotonic()
    while time.monotonic() - started < args.timeout:
        left = db.execute(
            "SELECT count(*) AS n FROM runs WHERE venue->>'batch' = %s "
            "AND state NOT IN ('done', 'failed')",
            (batch,),
        ).fetchone()["n"]
        if left == 0:
            break
        time.sleep(0.5)

    rows = db.execute(
        "SELECT state, extract(epoch FROM started_at - created_at)::float8 AS waited, "
        "extract(epoch FROM finished_at - started_at)::float8 AS worked, "
        "extract(epoch FROM finished_at)::float8 AS finished, "
        "extract(epoch FROM created_at)::float8 AS created "
        "FROM runs WHERE venue->>'batch' = %s AND finished_at IS NOT NULL",
        (batch,),
    ).fetchall()
    answered = db.execute(
        "SELECT count(*) AS n FROM outbox o JOIN runs r ON r.id = o.run_id "
        "WHERE r.venue->>'batch' = %s AND o.payload->>'text' LIKE '%%team-eng-billing%%'",
        (batch,),
    ).fetchone()["n"]
    db.execute("DELETE FROM runs WHERE venue->>'batch' = %s", (batch,))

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
