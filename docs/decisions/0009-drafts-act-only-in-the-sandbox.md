# 0009 — A draft agent can act, but only in the console sandbox

**Context.** The floor policy `platform.floor.agent-not-active` refuses every action of an
agent that is not published. A team should still be able to try an agent before a second
person approves it; otherwise the first real test happens in front of colleagues in chat.

**Decision.** The token service treats a `draft` agent as active for a run whose venue is the
console sandbox, and for no other run. A sandbox run is started from the console by a member
of the agent's team, acts as that person, uses only sources whose owners have already granted
access, and still asks before every write. Its output stays in the console. Suspended and
retired agents act nowhere, sandbox included.

**Alternatives.** (1) No sandbox for drafts: simplest, and the floor stays a one-line rule.
(2) A separate "preview" status that a team member sets: one more state to explain, and it
would let a preview agent be mentioned in chat.

**Consequences.** The meaning of "active" now depends on the venue as well as the status. The
venue is written by the API when it queues the run, not by the worker, and the rule is covered
by a test for each status. Nothing a draft does can be seen by, or act for, anyone outside its
own team.

**In production.** Unchanged. Workers should also lose write access to the `runs` table
columns the token service trusts (venue, principal), with a database role per process.
