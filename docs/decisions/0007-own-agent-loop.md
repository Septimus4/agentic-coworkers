# 0007 — Our own agent loop instead of a framework

**Context.** Agent frameworks provide a tool-calling loop, provider adapters and more.

**Decision.** The loop is about 60 lines of our own code. It hands every tool call to the
action gateway and handles three answers: a result, a refusal, or "a human must decide", in
which case it returns the conversation so the run can be parked.

**Consequences.** The parts that matter here (a token per action, durable pause and resume,
idempotent writes, results marked as untrusted) are in plain sight and under test, not hidden
behind framework hooks. Cost: we own retries, limits and message bookkeeping.

**In production.** Unchanged, unless a framework offers these properties natively.
