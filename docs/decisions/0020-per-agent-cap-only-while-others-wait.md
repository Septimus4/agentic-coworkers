# 0020 — The per-agent cap applies only while other agents have runs waiting

**Context.** Hundreds of teams share one pool of workers. The claim passed over every run of
an agent that already had `AGENT_MAX_RUNNING` in progress, always. The benchmark of
2026-11-15 (one team sending 80% of the questions at 8 a second, 16 slots) showed what that
bought and what it cost: the other teams waited 2.2 s at the median instead of 18.5 s
without a cap, but while only the busy team had work queued, half the slots stayed idle and
throughput fell from 5.04 to 3.21 runs a second.

**Decision.** The cap orders the queue instead of filtering it. A claim takes the oldest
waiting run of an agent under its cap; only when there is none does it take the oldest
waiting run of any agent. Both are subqueries of the one `UPDATE … FOR UPDATE SKIP LOCKED`,
joined by `COALESCE`, and Postgres runs the second only when the first finds nothing. The
set of agents at their cap is computed once per claim from the running rows
(`runs_running`), not once per waiting run.

Measured with the same benchmark: 5.02 runs a second, the other teams' wait 2.2 s / 4.4 s
(p50 / p95), unchanged; the flooding team's wait halved (37 s to 18 s at the median).

**Alternatives.** (1) Keep the hard cap and tell operators to raise it as they add workers:
the idle slots stay, and a higher cap weakens the protection. (2) Weighted fair queuing
across agents (a virtual clock per agent): fairer between several busy teams, but a table or
column of state that every claim updates, for a case not seen yet. (3) Preempting a run when
another team arrives: a run is minutes of model calls and tool actions, and stopping one
midway is not safe.

**Consequences.** A slot the busy team takes while nobody else waits is held until that run
ends; another team that arrives just then waits for the next slot to come free, not for the
polling interval. With 16 slots and 3 s runs that is a fraction of a second, which the
benchmark shows; with few slots and long runs it would be longer. A team over its cap can
still be starved while others keep it busy, as before. The cap stays approximate under
concurrent claims.
