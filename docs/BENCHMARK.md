# Load benchmark

How the run pipeline behaves under load, measured with [scripts/bench.py](../scripts/bench.py)
on 2026-11-14. Each run is the on-call agent answering "who owns billing?": claim from the
queue, model call, policy decision, token, MCP call to the code connector, two requests to
Gitea as the asker, second model call, answer written. All answers were checked to be correct.

The stand-in model replaces the provider, so the numbers are about the platform. To make the
workload realistic it simulates 1.5 s per model call (3 s per run), which is close to what
`gpt-5.5` took in the live traces.

The platform caps one agent at `AGENT_MAX_RUNNING` runs in progress (default 8), so that teams
share the workers. The benchmark uses a single agent: set `AGENT_MAX_RUNNING` above the number
of worker slots to reproduce these figures.

**Re-measured after the reliability changes** (conversation saved after every turn, one
transaction for reply and finish, the per-agent cap in the claim query): 4 workers × 4, 200
runs, **4.93 runs per second**, 3.09 s per run at the median. Unchanged from the table below.

**One run with the real model** (`gpt-5.5`, 2 workers × 4, the default cap of 8, 200 runs):
3.43 runs per second, 2.2 s per run at the median, 200 of 200 answers correct. Eight slots at
2.2 s each predict 3.6, so the cap and the platform cost little at this load.

Everything ran on one machine (Intel(R) Core(TM) i9-14900K, 32 threads), with single instances of Postgres, the
API and token service, the code connector and Gitea. Only workers were scaled.

## With model latency (3 s per run)

| Worker processes | Runs at a time, each | Runs queued at once | Runs per second | Time a worker spent per run (p50 / p95) |
|---|---|---|---|---|
| 1 | 1 | 30 | 0.32 | 3.08 s / 3.10 s |
| 1 | 4 | 100 | 1.28 | 3.10 s / 3.13 s |
| 2 | 4 | 150 | 2.53 | 3.09 s / 3.13 s |
| 4 | 4 | 200 | 4.92 | 3.09 s / 3.13 s |

- **Throughput is linear in workers × concurrency**: 0.32 runs per second per slot, from 1 slot
  to 16. Nothing shared is in the way at this load.
- **The platform adds about 0.1 s to a 3 s run.** Queue, policy, token and connector together
  are roughly 3% of the time; the model is the rest.
- **Workers are cheap**: about 95 MB each and close to idle CPU, because a run spends its time
  waiting. This is why one worker process handles several runs at once
  (`WORKER_CONCURRENCY`, default 4).

The queue wait is not reported here on purpose: every run was queued in the same instant, so
the wait only shows how long the backlog took to drain (half of the total time at the median).
It says nothing about the wait at a steady arrival rate below capacity, which is the 0.5 s
polling interval at most.

## Without model latency: the platform's own ceiling

| Worker processes | Runs at a time, each | Runs queued at once | Runs per second | Time a worker spent per run (p50) |
|---|---|---|---|---|
| 1 | 4 | 300 | 36.6 | 0.10 s |
| 4 | 4 | 600 | 58.7 | 0.26 s |

Four times the workers gave 1.6 times the throughput, and each run took 2.6 times longer:
something shared is saturating at around 60 runs per second. The candidates are the single
token service process, the single code connector, and Gitea; this benchmark does not tell them
apart. With a real model that ceiling is two orders of magnitude above what 16 slots can use.

## What this means for Foo

At 3 s per run, 16 slots answer about 5 questions per second, or 17,000 an hour. Foo has 3,021
people; if each asked 20 questions in a working day, the peak hour would be perhaps 15,000.
Four worker containers would carry that, and the provider's rate limit would be reached long
before the platform's.

## What is not measured

- Intake through Mattermost (one WebSocket per bot) and delivery; runs were queued directly.
- Many agents at once, the mesh, runs waiting for approval.
- A real model: its latency varies and its rate limits push back.
- More than one instance of the API, a connector or the surface. All three are stateless
  apart from Postgres, so they should scale out, but that is a claim, not a measurement.
- Autoscaling. The signal to scale on would be queue wait (`coworkers.queue.wait`), which is
  exported; no autoscaler is wired to it.

## Reproduce

```sh
MODEL_DEFAULT=scripted SCRIPTED_DELAY_MS=1500 WORKER_CONCURRENCY=4 \
  scripts/compose.sh up -d --scale worker=4 worker
uv run python scripts/bench.py --runs 200 --label "4 x 4"
scripts/compose.sh up -d --scale worker=1 worker   # back to the configured model
```
