# 0014 — A team's choices for its agent are policies, under the platform's ceilings

**Context.** Hundreds of teams will want their agent to behave differently: a triage agent
that comments on tickets without asking each time, a knowledge agent that never writes at
all, a cheaper model for a busy channel. Rule 2 says the platform sets limits and a team
chooses within them, but until now only the platform's policies existed.

**Decision.** A team sets, per agent version: a model (from the names the platform offers), a
step limit (at most the platform's), and per action either "off" or "without asking each
time". The per-action choices are turned into Cedar policies about that one agent
(`policy/team.py`) and evaluated together with the platform's for every decision. Because
`forbid` wins, a choice can narrow what the platform allows and cannot lift a ceiling. The
choices are part of the version, so they are versioned, audited and take effect only after a
second team member approves.

The platform now has three kinds of ceiling for writes, as examples of the pattern: never
(deleting), a fresh approval every time (closing a ticket), and the person's own approval,
which a team cannot waive for its members (creating a ticket). What is left for a team to
waive is what no ceiling covers (commenting on a ticket).

**Alternatives.** (1) Let teams write Cedar: the most flexible, and nobody outside the
platform team would. (2) Flags in the manifest read by the token service: less code, but a
second place where authorisation is decided, outside the policy engine and its tests.
(3) Teams can only restrict: simplest to defend, and it pushes every recurring write onto
each person's standing approval.

**Consequences.** One engine decides everything, and the decision names the team's policy
(`team.allow.tickets.comment`) in the audit log. "Without asking" removes a person from the
loop for that action, so it weakens the protection against an injected write; that is why
platform ceilings exist for the actions where it matters, and why the choice needs a second
person. Only fixed choices for well-formed action names become policy text.

**In production.** Source owners set the ceilings for their own source's actions from the
console; team choices are shown to them when they grant access.
