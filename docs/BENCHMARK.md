# Load benchmark

How the platform behaves under load, measured with [scripts/bench.py](../scripts/bench.py).
Each run is an agent answering "who owns billing?": claim from the queue, the directory of
agents it could consult, model call, policy decision, token, MCP call to the code connector,
two requests to Gitea as the asker, second model call, answer written. Every answer was
checked; all were correct unless a row says otherwise.

The stand-in model replaces the provider, so the numbers are about the platform. To make the
workload realistic it simulates 1.5 s per model call (3 s per run), close to what `gpt-5.5`
took in the live traces. Rows marked "no model time" remove it to find the platform's own
ceiling.

Everything ran on one machine (Intel Core i9-14900K, 32 threads, 64 GB), with single instances
of Postgres, the API and token service, the code connector and Gitea. Only workers were
scaled. First measured on 2026-11-14; the sections below were measured on 2026-11-15, after the
move to SQLAlchemy Core ([decision 0019](decisions/0019-queries-built-with-sqlalchemy-core.md)).

## Summary for Foo

Foo has about 3,000 people in hundreds of teams. At 20 questions a person a day, the peak hour
is perhaps 15,000 questions, about 4 a second.

- **At that peak**, spread over 300 agents, 16 worker slots answer every question with a wait
  for a worker of 0.2 s at the median and 0.5 s at the 95th percentile. Four worker
  containers carry it.
- **A year of history** (15 million runs, 7.3 GB) changes nothing on the path a question takes,
  once three missing indexes were added (they are now in `schema.sql`).
- **The platform scales out to about 55 runs a second** (192 slots), 13 times that peak. There
  the shared parts saturate, Gitea first, which is Foo's system, not the platform's.
- **The first limit hit was Postgres connections**, at about 64 slots with the default of 100.
  The platform database now allows 300, enough for 25 workers.
- **The per-agent cap keeps one team's flood from stalling the others**, and no longer leaves
  slots idle: it applies only while other teams have runs waiting (see below).
- **The move to SQLAlchemy Core** costs about 6 ms of worker CPU per run. With model time it is
  not measurable in throughput; at the no-model ceiling it is 4 to 12%.

A provider's rate limits, not the platform, are the first thing Foo would hit.

## SQLAlchemy Core against the SQL text it replaced

The same machine and day, the image of the commit before the change (`82be4f5`) against the
one after it, three runs each:

| Workers × runs at a time | Model time | Runs queued at once | Before (runs/s) | After (runs/s) |
|---|---|---|---|---|
| 1 × 4 | none | 300 | 39.2 | 34.5 (−12%) |
| 4 × 4 | none | 600 | 59.4 | 57.0 (−4%) |
| 4 × 4 | 3 s | 200 | 4.93 | 4.91 |

Worker CPU per run went from about 9 ms to about 15 ms. A profile of one worker under load put
7.6 ms of each run in SQLAlchemy, spread over building statements, computing their cache keys
and the greenlet bridge to asyncio: no single hot spot. Compiled statements are cached (a cache
miss happens once per statement shape and engine). Removing the connection check before each
checkout (`pool_pre_ping`) made no measurable difference, so it stays. With a model in the loop
the cost is 0.2% of a run.

## Hundreds of teams at Foo's peak

300 agents, each its own team's (copies of the on-call agent with the same access, so every
run's directory lists 299 others), 4 questions a second arriving steadily, 3 s of model time,
4 workers × 4:

| History in `runs` | Runs | Done per second | Wait for a worker (p50 / p95) | Time a worker spent per run (p50) |
|---|---|---|---|---|
| none | 600 | 3.92 | 0.19 s / 0.45 s | 3.10 s |
| 2 million | 600 | 3.92 | 0.23 s / 0.46 s | 3.10 s |
| 15 million (a year) | 600 | 3.92 | 0.22 s / 0.46 s | 3.10 s |

The wait is close to the workers' 0.5 s polling interval: nobody queues at this rate. The time
per run is the same as with a single agent, so ranking 300 agents for every run's directory
costs nothing visible.

## One team floods, the others keep asking

100 agents; one of them gets 80% of the questions, arriving at 8 a second, above the 5.2 that
16 slots can answer:

| Cap | Done per second | Wait, the flooding team (p50 / p95) | Wait, everyone else (p50 / p95) |
|---|---|---|---|
| 8, always (as first built) | 3.21 | 37 s / 70 s | 2.2 s / 4.4 s |
| None (`AGENT_MAX_RUNNING=1000`) | 5.04 | 13 s / 24 s | 18.5 s / 26 s |
| **8, only while others wait (now)** | **5.02** | 18 s / 28 s | **2.2 s / 4.4 s** |

As first built, the cap did what it is for, the other teams served within seconds while the
flooding team queued behind its own backlog, but it was not work-conserving: while only the
busy team had work queued, half the slots stayed idle and throughput fell by a third. The
claim now takes a run of an agent over its cap only when no other agent has one waiting
([decision 0020](decisions/0020-per-agent-cap-only-while-others-wait.md)). The others' wait is
unchanged, throughput is back to what 16 slots give, and the flooding team's wait halves. A
slot the busy team takes while nobody else waits is held until its run ends, so a team that
arrives then waits for the next slot to come free; with 16 slots of 3 s runs that is part of
a second, inside the figures above.

With the busy team's share at what the cap allows (50% of the runs, a burst of 400 queued at
once), every setting behaves as first in, first out: 5.12 runs per second both before and after
the change, everyone waiting about 37 s at the median for the backlog to drain.

Measured on 2026-11-15, 4 workers × 4, the stand-in model at 1.5 s per call.

## A year of history

15 million finished runs over the past year, from 3,000 people, for the seeded agents. The run
path (claim, directory, decision, token, answer, delivery) was unaffected. Every other query
on `runs` was timed with `EXPLAIN ANALYZE` against that table:

| Query | Runs it for | Before | After |
|---|---|---|---|
| Runs a person started in the last minute | Every chat message | 0.05 ms | 0.03 ms |
| Oldest claimable run | Every claim | 0.02 ms | 0.02 ms |
| Messages waiting for delivery | Every 0.5 s per surface replica | 0.2 ms | 0.2 ms |
| Consulted runs still open | Every `agents.ask` that waits | 0.02 ms | 0.02 ms |
| Consultations so far in one request | **Every `agents.ask`**, in the token service's transaction | 450 ms | 0.04 ms |
| Latest check runs of a version | Agent page, polled while checks run | 470 ms | 0.08 ms |
| Run list, for an admin | Console | 630 ms | 0.04 ms |
| Run list, for a person in a team | Console | 750 ms | under 1 ms |
| Agent directory with this week's runs | Console | 220 ms | 150 ms |
| Run list filtered by a busy agent and a rare state | Console, admin | 310 ms | 370 ms |

Three indexes fixed the first four slow rows: on `venue->>'root_run'`, on the check runs of a
version, and on `created_at`. The person's run list also needed its query rewritten. Asked as
one condition ("mine or my teams' agents'"), Postgres walked every run newest first; with the
new index that got worse, 6.4 s for a new hire whose team's agent is rarely used. It is now one
part per agent and one for the person's own runs, each stopping at 100, with the team's agents
named so the planner knows how many runs each has.

The agent directory counts this week's runs of every agent (about 290,000 at Foo's rate); that
is the page's own cost. The last row reads every run of one agent until it finds 100 in a rare
state; it is an admin's filter and left as it is.

## Scaling out

Workers × 8 runs at a time, 3 s of model time, 300 agents, 150 runs per slot queued at once:

| Slots | Done per second | Of linear | Postgres connections (peak) | Notes |
|---|---|---|---|---|
| 16 (4 × 4) | 4.91 | 100% | 41 | one agent, 4 runs at a time each |
| 64 (8 × 8) | 19.8 | 97% | 95 | at the default limit of 100 |
| 96 (12 × 8) | 18.3 | 60% | 98 | **80 "too many clients" errors; 78 of 1,500 runs not answered** |
| 96 (12 × 8) | 29.4 | 96% | 135 | `max_connections=300` |
| 128 (16 × 8) | 38.6 | 94% | 176 | |
| 192 (24 × 8) | 54.9 | 89% | 256 | Gitea and its Postgres saturated |

At 192 slots, Gitea used 1.5 cores and its database one core, against 1.3 cores for all 24
workers together and 0.8 for the platform's database. That matches the ceiling with no model
time.

**The connection budget.** A worker process keeps up to ten connections. The platform database
in `deploy/compose.platform.yml` now allows 300, which is room for about 25 workers next to the
other processes. Past that the answer is a pooler in front of Postgres (PgBouncer in transaction
mode, with psycopg's prepared statements turned off or PgBouncer 1.21 or later), not a higher
limit.

## Without model time: the platform's own ceiling

| Workers × runs at a time | Runs queued at once | Runs per second | Time a worker spent per run (p50) |
|---|---|---|---|
| 1 × 4 | 300 | 34.5 | 0.10 s |
| 4 × 4 | 600 | 57.0 | 0.26 s |

Four times the workers give 1.6 times the throughput. The CPU sampled during these runs names
what saturates: Gitea (1.4 cores) and the Postgres behind it (0.8), then the workers, then the
platform's own Postgres. The token service and the code connector stay under 0.3 cores each.

## With model time, a single agent (2026-11-14)

| Workers × runs at a time | Runs queued at once | Runs per second | Time a worker spent per run (p50 / p95) |
|---|---|---|---|
| 1 × 1 | 30 | 0.32 | 3.08 s / 3.10 s |
| 1 × 4 | 100 | 1.28 | 3.10 s / 3.13 s |
| 2 × 4 | 150 | 2.53 | 3.09 s / 3.13 s |
| 4 × 4 | 200 | 4.92 | 3.09 s / 3.13 s |

The platform adds about 0.1 s to a 3 s run. Workers are cheap: about 110 MB each and close to
idle CPU, because a run spends its time waiting. **One run with the real model** (`gpt-5.5`,
2 × 4, the default cap, 200 runs): 3.43 runs per second, 2.2 s per run at the median, all
answers correct.

## What is not measured

- Intake through Mattermost (one WebSocket per bot) and delivery to it: runs are queued
  directly. The intake query itself is in the table above.
- The mesh under load: the stand-in model never calls `agents.ask`. Its queries are timed above.
- Runs waiting for approval, and the audit chain under many decisions a second: every decision
  takes one lock, so decisions are serialised. At 55 runs a second that held; its limit is not
  known.
- More than one instance of the API, a connector or Gitea, so the ceiling above is one
  machine's and one Gitea's.
- A real model at scale: its latency varies and its rate limits push back.
- Autoscaling. The signal would be the queue wait (`coworkers.queue.wait`), which is exported.

## Reproduce

Start the run path with the stand-in model and the size to measure. The default cap does not
hold back a single agent, which takes every idle slot when nobody else waits; set
`AGENT_MAX_RUNNING=1000` only to measure without a cap:

```sh
MODEL_DEFAULT=scripted SCRIPTED_DELAY_MS=1500 WORKER_CONCURRENCY=4 \
  scripts/compose.sh up -d --scale worker=4 api code worker
```

Then one of:

```sh
uv run python scripts/bench.py --runs 200 --label "4 x 4"                  # a burst, one agent
uv run python scripts/bench.py --runs 600 --agents 300 --rate 4            # Foo's peak
uv run python scripts/bench.py --runs 400 --agents 100 --hot 0.8 --rate 8  # one team floods
uv run python scripts/bench.py --seed-history 15000000                     # a year (about 5 min)
uv run python scripts/bench.py --drop-history
```

Each prints one line of JSON: throughput, waits, time per run, peak connections, and the
busiest containers by CPU. Afterwards, back to the configured model:

```sh
scripts/compose.sh up -d --scale worker=1 api code worker
```
