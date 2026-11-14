# 0015 — An agent's checks assert on the record, change nothing, and gate publishing

**Context.** Rule 3 calls an agent a tested artifact, and until now "tested" meant that
someone could try a draft in the sandbox. With hundreds of teams changing prompts, the second
team member who approves a version reads a text diff and cannot tell what it does to the
agent's behaviour. Nobody central can review each change, so the test has to travel with the
agent and the platform has to enforce it.

**Decision.** A version carries checks, written by its team: a question, and what the record
must show afterwards (`uses`, `asks` or `never` an action, or `private`). A team member runs
them from the console. Each is a run of that version as that person against the real systems,
in which the token service decides every write and performs none. A version that has checks
is published only when the latest run of every check passed, and the result is computed from
the audit log, not stored.

Checks assert on what the agent did, never on what it said. This is a choice, not a
shortcut: the agent's team may see actions and decisions of any run, and may not see content
read in a colleague's name. An expectation about the answer's text would turn the results
page into a way to ask yes-or-no questions about what a better-placed teammate can read.

**Alternatives.** (1) Assert on the answer, by pattern or with a second model as judge: it
covers correctness, which this does not, at the price of the leak above, a second model call
per check, and results that are harder to reproduce. (2) Recorded or mocked tool results
instead of the real systems: reproducible and free, but every team would have to build
fixtures, and fixtures drift from the systems the agent will meet. (3) Advisory checks with
no gate: no friction, and nobody runs them. (4) Require checks on every version: stronger on
paper, and it invites one trivial check; a version without checks is shown as untested
instead, to the reviewer and on the agent's page.

**Consequences.** A reviewer approves behaviour that was observed, not only text. The dry run
is one branch in the token service, after the decision is recorded, so a check exercises the
same policy path as a real run. Costs: each check is a run and so a few model calls (at most
eight checks per version); a result depends on who ran it, because reads use that person's
access; a pass is one sample of a model that varies; a team can delete a check, though only
as a reviewed change; checks do not judge whether an answer is right.

**In production.** Run the live version's checks on a schedule and when the model behind a
name changes, and tell the team when one starts failing. Let a source's owners add checks
that every agent using their source must pass. Take several samples per check. Have the merge
pipeline run the checks of agents kept in Git before it publishes them.
