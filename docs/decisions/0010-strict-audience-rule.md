# 0010 — A strict audience rule, with sharing left to the asker

**Context.** An agent reads sources with the asker's permissions and then answers in a
channel. In Foo's data, 75 of the 1,335 members of `#eng-all` cannot open the code repositories
or the `eng` ticket project, so the answer to "who owns billing?" would show them something
the source system keeps from them. Mattermost refuses ephemeral posts from bots.

**Decision.** Connectors mark each item `everyone` (every employee can open it) or
`restricted`. If a run used anything restricted and was asked in a channel, the surface sends
the answer to the asker as a direct message and posts a one-line notice in the thread. The
asker can share the answer into the thread with one button; that is recorded as their act.
Unmarked or truncated results count as restricted.

**Alternatives.** (1) Prove the room may hear it: compare the channel's members with the
item's audience and post publicly when the first is a subset of the second. Exact, and it would
keep more answers in the open, but it needs member lists from every source and from chat, kept
fresh, and in Foo's data it would still fail for every large engineering channel. (2) Trust the
team: let an agent's owners declare a channel safe. Simple, and wrong the day someone outside
the audience joins the channel. (3) Always answer in the thread, as most chat bots do.

**Consequences.** Answers about code and engineering tickets arrive privately, even in
channels where nearly everyone could have read them; one click puts them in the open, by a
person who is then accountable for it. Wiki answers stay in the thread. The rule is a few lines
and has no data to keep in step.

**In production.** Add alternative 1 as an optimisation for channels that are synced from an
IdP group which the source also uses, where the subset can be proven from group names alone.
