# 0001 — Postgres is the queue

**Context.** Chat events must become runs exactly once, workers must scale out, and a run may
wait hours for a human. A broker (Redis, RabbitMQ) would be a second stateful system, and
enqueueing would no longer be atomic with the state change that caused it, which is the problem
a transactional outbox exists to solve.

**Decision.** A run row is the queue entry. Workers claim with `FOR UPDATE SKIP LOCKED` and a
lease they renew. `event_key` is unique, so a replayed event creates no second run. A run that
waits for approval is a row in state `waiting_approval`, not a held worker.

**Consequences.** One stateful dependency. Enqueue, state and audit commit together. Throughput
is bounded by Postgres, which is far above what chat traffic for a few thousand people produces.

**In production.** PgBouncer, a partitioned or archived `runs` table, KEDA scaling on queue
depth. Move to a broker only if measurements say so.
