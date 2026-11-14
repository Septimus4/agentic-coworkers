# 0011 — The mesh: a consulted agent is a run of its own, for the same person, read-only

**Context.** With hundreds of teams, questions cross team lines and people do not know which
agent to ask. Agents need to consult each other without becoming a way around permissions, a
way to act without accountability, or an unbounded fan-out.

**Decision.** `agents.ask(agent, question)` is an action decided by policy like any other.
When allowed, the token service starts a run of the consulted agent with the same human as
subject and the callers recorded in the actor chain (`act` in every token it then gets). The
asking run parks in `waiting_agent`, holding no worker; the answer is written into its action
ledger and wakes it. Platform policies cap depth at 2, forbid loops, allow four consultations
per request, and make a consulted agent read-only. The mesh is open: any live agent may consult
any other.

**Alternatives.** (1) A synchronous call from one worker to another: simple, but it holds a
worker for the whole chain and deadlocks a small pool. (2) The caller passes its own identity
and the callee trusts it: the classic confused deputy. (3) A per-pair allow list of who may
consult whom: more control, and a table nobody keeps up to date; unnecessary while the callee
acts as the person and only reads. (4) The A2A protocol between agents: the right shape for
agents outside the platform, more than is needed inside one trust domain.

**Consequences.** Opening the mesh adds no access and no ability to act. The cost is latency
(each hop is a queue hand-off and at least one model call) and tokens, bounded by the caps. A
consulted agent cannot ask a clarifying question back or propose a change; the person has to
go to that agent directly for those.

**Later.** [Decision 0016](0016-a-searched-directory-and-a-question-back.md) adds a question
back and a searched directory. Proposing a change is still left to the person.

**In production.** A token budget per chain, a searchable directory once there are more agents
than fit in a tool description, per-team opt-out of being consulted, and A2A at the edge for
agents that live outside the platform.
