# Notes for reviewers

Hi! These are my notes for whoever reviews this. They cover why I built things the way I did,
what I cut, what I tested and what I didn't, what I'd change for a real production app, and
how I'd run this if it were a real project. The design itself is in
[docs/DESIGN.md](docs/DESIGN.md), and how to run it is in the [README](README.md).

## Where to start

1. The [README](README.md): what it is, how to run it, what to try.
2. [docs/DESIGN.md](docs/DESIGN.md): the design in a few pages.
3. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): every flow with a diagram, plus a
   [status table](docs/ARCHITECTURE.md#status) of what's built and how I checked it.
4. [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) and [docs/SAFETY.md](docs/SAFETY.md): what can
   go wrong, what stops it, and the test for each.
5. If you want to read code, start with these four files: `sts/service.py` (decides and issues
   tokens), `agent/gateway.py` (every action goes through it), `connectors/base.py` (checks the
   token) and `audience.py` (decides who sees an answer).

## What I focused on

The brief asks for agents that "any and all teams" can set up. With hundreds of teams doing
that, nobody can review every agent by hand. So I focused on one question: how can a team set
up an agent on its own, and the company still be safe when the agent, the team or the model
gets something wrong?

My answer is three rules:

1. An agent never knows more than the person asking, and never says more than the room is
   allowed to hear.
2. Every action is allowed, needs a human, or is forbidden.
3. An agent is versioned, owned by a team and tested before it goes live.

The first two are enforced in one place: the model can't do anything without a token, and the
token service only issues one after a policy decision. So the safety tests assume the model is
fully hijacked, and check that it still can't do anything it shouldn't.

A few things in Foo's data drove specific features:

- 75 of the 1,335 people in `#eng-all` can't open any code repository. Answering in the channel
  would leak what the asker can see, so answers built on private sources go to the asker by DM.
- A lot of the content is out of date, so answers cite their sources with dates.
- Foo's draft AI policy asks for an owner and an approval path, so every agent has an owning
  team, versions, and a second person who approves each version.

## How I used AI

Most of the code was written with an AI coding assistant, which the brief allows. It worked
under the rules in [AGENTS.md](AGENTS.md): things it must never break, small commits, and docs
and tests in the same commit as the change. I decided the scope and the main design choices:
the three rules, Cedar, a token per action, the IdP, the server-rendered console, and later the
switch to SQLAlchemy Core and the scale benchmark. What the final code review covered is
listed further down.

## Decisions and their downsides

Each one has a short record with the alternatives in [docs/decisions/](docs/decisions/README.md).

| Decision | Downside |
|---|---|
| Postgres is the queue | One database limits throughput, but it's measured far above what Foo needs |
| Cedar policies with three outcomes | The Python binding is community-maintained, and teams shouldn't have to write Cedar themselves |
| One token per action | An extra call per action, a signing key to protect, and our own token service to run |
| Query the systems directly, no search index | Answers are only as good as each system's own search |
| Chat-completions API behind our own interface | No provider-specific features; the newest OpenAI models need another adapter |
| Workers hold no credentials | Replies take one more hop |
| Our own agent loop | We handle retries and limits ourselves |
| Console roles come from IdP groups | A group change can take up to eight hours to apply |
| Drafts can only act in the sandbox | Whether an agent is "active" depends on where the run started |
| A strict rule for who sees an answer | Most engineering answers go out by DM, one click away from public |
| Agents consult each other as the same person | Each hop adds latency, and a consulted agent can't make changes |
| Search the agent directory, and allow a question back | Word search misses synonyms (hence search by meaning too), and a consulted agent re-reads its sources after a question back |
| Find agents by words and by meaning | Depends on a second model, with an embedding call per run once there are more than eight agents |
| A context budget kept by clearing old results | Cleared results may need to be read again, and sizes are estimates |
| Checks as a gate before publishing | Checks see what an agent did, not whether its answer was right, and a pass is one sample |
| SQLAlchemy Core instead of raw SQL | A big dependency, generated SQL, and about 6 ms more CPU per run (nothing next to model time) |

## Shortcuts

These are shortcuts to fit the exercise, not things I'd defend for production. Each one is
small to change.

- **Keycloak stands in for Foo's IdP**, and Foo's systems keep their own logins. People are
  matched by username across systems, which works because the seed data is consistent.
- **Gitea and Redmine are called as admin**, with an "act as this user" header. The token
  controls who can trigger that, but the admin credential is still there.
- **Services share one secret** to reach the token service, and all processes use the same
  database user.
- **Private channels are spotted by type** (private channels and group DMs), because the seed
  has nothing that marks a channel as HR or similar.
- **The wiki is read with one service account** that sees what every employee sees, because
  BookStack's API can't act as a user. Agents can't see restricted books at all.
- **Two team groups act as auditors**, and the only platform admin is the system admin, who is
  also in every team.
- **Everything polls Postgres** every half second instead of using notifications.
- **Limits are counts, not budgets.** There's a cap per agent and a rate limit per person, but
  nothing limits tokens or money per run or per team.
- **The quality suite checks answers with patterns**, not with a person or a second model.
- **The stand-in model used in CI** only understands three kinds of request. It proves the
  pipeline works, not that the agents are useful.

## What I tested, and what I didn't

**Tested.** Format, lint, types and 216 tests run on every commit. 69 safety controls each have
a test, and [docs/SAFETY.md](docs/SAFETY.md) is generated from them. CI also starts everything
from a clean clone and runs the connector tests against Foo's systems and an end-to-end test
through the real Mattermost, Redmine and Keycloak. I ran the quality suite (16 questions)
against two real models, and both got 16 out of 16.

**Load** (details in [docs/BENCHMARK.md](docs/BENCHMARK.md)). One machine, with the stand-in
model pretending each run takes 3 s:

- At Foo's likely peak (about 15,000 questions an hour) spread over 300 agents, a question
  waits about 0.2 s for a worker. That's the same with an empty database and with a year of
  history (15 million runs).
- Workers scale up to about 55 runs a second (192 slots, 89% of linear). At that point Foo's
  Gitea is maxed out, not the platform. That's about 13 times the peak, and a model provider's
  rate limits would hit well before that.
- Load testing found a few real problems, which I fixed. Postgres ran out of connections at
  around 64 slots. Four queries read the whole table once there was history, one of them on
  every agent-to-agent call. The console's run list needed a rewrite: adding an index alone
  made it worse (6.4 s for some people).
- The per-agent cap works: while one team floods the queue, other teams wait about 2 s instead
  of 18 s. As first built it also left workers idle when only that team had work (3.2 runs a
  second instead of 5.0). It now applies only while other teams have runs waiting, which gave
  back the throughput and kept the 2 s (decision 0020).

**Not tested or not reviewed.**

- The final code review covered the token service, the action gateway, the loop, the queue,
  the worker, delivery and the console's change handlers. It didn't fully cover the
  connectors, the mesh, skills, the provisioner or the console's pages. Checks, directory
  search, the question back and the context budget came after that review.
- I didn't measure test coverage.
- I haven't re-run the quality suite since the last policy and prompt changes, the context
  budget and the switch to SQLAlchemy. It's also too easy: both models scored 16 out of 16, so
  it can't tell a strong model from a cheap one.
- I didn't load-test intake through Mattermost, agents consulting each other, approvals or the
  audit log.

The risks I know about and haven't fixed are in
[docs/THREAT_MODEL.md](docs/THREAT_MODEL.md#residual-risks).

## What I'd change for production

**Identity and secrets**
- Put chat and all the source systems behind the same IdP. Then the token service wouldn't need
  to trust "Mattermost says who posted": it could use IdP-issued delegation (token exchange with
  an actor claim), and the systems would accept per-user tokens instead of admin
  impersonation.
- Workload identity or mutual TLS between services instead of a shared secret.
- A separate database user per process, so a hijacked worker can't edit the data the token
  service decides from. This is the biggest risk left in the threat model.
- Secrets in a vault, and key rotation with an overlap period.

**Data**
- A retention schedule for stored conversations, agreed with Legal, and deletion on request.
- A zero-retention, fixed-region deal with the model provider, or a self-hosted model. A model
  gateway in front of it for keys, budgets, fallback and logging rules.
- A real "restricted" label on channels instead of guessing from the channel type.
- Copy the audit log's hash chain outside the database, and send it to the SIEM.

**Scale and operations**
- Kubernetes, with workers scaled on queue wait time (`coworkers.queue.wait` is already
  exported).
- PgBouncer once there are more than about 25 workers. Partition and archive `runs`. Use
  `LISTEN/NOTIFY` instead of polling.
- Proper migrations with Alembic, built from `tables.py`, and indexes created `CONCURRENTLY`,
  instead of applying `schema.sql` at every start.
- One Mattermost plugin, or one gateway account, instead of a websocket per bot. A websocket
  per bot won't hold up with hundreds of agents, and a plugin also allows a side panel,
  message-menu actions and streaming.
- Budgets in tokens and money per run, agent and team. Alerts on refusal and error rates,
  dashboards per team, and a runbook for the kill switch.
- Signed and scanned images, staged rollouts, and the quality suite on a schedule with the
  real model.

**Governance**
- Replay policy changes against past decisions before publishing them.
- Access reviews: grants about to expire go back to the source's owners, and agents lose their
  sponsor automatically when that person leaves.
- Re-run each agent's checks on a schedule and whenever the model behind it changes, several
  times each. Let source owners require checks from every agent that uses their source.
- Treat other people's messages in a thread as untrusted input, like source results already
  are.

## What needs work

- **Answer quality isn't measured properly.** This is the biggest gap. More on it below.
- **Checks don't judge answers.** They show what an agent did, not whether its answer was
  right.
- **The per-agent cap leaves workers idle** (being fixed separately).
- **The console is the biggest part of the code**, and the least interesting part of the
  problem. I'd build less of it and put that time into evaluation.
- **Surface replicas don't share bots.** The first replica to start holds all of them.
- **Search by meaning isn't measured.** It works on the examples I tried, but I have no recall
  numbers.

## What could come next

- Expose the platform as an MCP server, so IDE assistants and other agents can use the same
  agents under the same rules.
- Scheduled runs and event triggers (a nightly digest, an agent that reacts to new tickets).
- Create an agent from a short description, with checks suggested automatically.
- Add a new source from the console, with its owners and the checks they require.
- Feedback buttons on answers, feeding the corpus described below.
- Forms for skill parameters, a slash command, streaming answers.
- Token and cost budgets per team, visible to the team.
- Long-term memory per team, following the same rule for who sees what.

## How I'd run this as a real project

I built this quickly from a brief and seed data. For a real project I'd start somewhere else:
with the questions people actually ask.

### 1. Build a corpus of real questions first

Before writing much code, I'd collect real questions:

- **From Mattermost**: questions people already ask in team and help channels, and the answers
  they got. Only with the channel owners' and Legal's OK, never from restricted channels, and
  with names removed.
- **From the people themselves**: a short survey per team ("what do you ask your colleagues,
  and where do you look it up?") and a few interviews with the teams that get asked the most
  (IT, on-call, deal desk).
- **From a mix of people**: different teams, roles and permission levels. The right answer
  depends on what the asker is allowed to see.

Next, I'd **annotate part of it by hand**. For each question: the expected answer or the facts
it must contain, the sources that have them, who's allowed to see the answer, and whether it
should lead to an action, an approval or a refusal. Two people would annotate the same sample,
so I can see where they disagree and fix the guidelines. That gives a small baseline I can
trust.

Then I'd **grow it with synthetic data**: rephrasings and variants of the annotated questions,
plus new questions generated from documents the corpus doesn't cover yet, with labels proposed
by a model. I'd check a sample of those by hand, and keep the hand-annotated set aside as a
test set that's never used for tuning. That gives a corpus big enough to compare options, with
a core small enough to trust.

**Why this matters so much.** Without a corpus, "the agent is good" is just an impression.
With one:

- Every choice becomes something I can measure: the model, the prompt, retrieval, the context
  budget, how sources are cited. The current quality suite can't do that, since both models
  got 16 out of 16.
- Permission leaks can be tested at scale, because the corpus says who may see each answer.
- It shows which systems answer the most questions, which tells me which connectors to build
  first.
- It becomes the regression test for every change after that, and the reference for cost and
  latency choices. A cheaper model only saves money if it's good enough on this corpus.
- It gives content owners a concrete list to fix: questions their systems can't answer, or
  answer with outdated content.

### 2. Plan features, integrations and milestones

With the corpus in hand, I'd plan three things:

- **Features**, ranked by how many real questions they help with: what to answer, which
  actions are worth automating, and which should always need a person.
- **Tools and services to integrate**: the IdP (and SCIM for people and groups), Mattermost (a
  plugin instead of a bot per agent), each source system in the order the corpus suggests, a
  model gateway, a vault, observability and the SIEM. For each one: how it authenticates a
  person, whether it can act as that person, and who owns it.
- **Milestones**: the security core first (identity, policy, tokens, audit), then one
  read-only source end to end, then approvals and writes, then the console for teams, then
  agents consulting each other. Each milestone usable and measured against the corpus.

### 3. Build in small pieces

I'd split the work so each step needs as little context as possible. First the fixed
contracts: the token format, the connector interface, the policy schema, the table
definitions. Then small changes that each touch one module behind one contract, with tests
written first as the spec.

That works well for AI coding agents, which are good at a narrow, clearly specified task and
bad at a vague one spread across the codebase. It works for human review too: each change is
small enough to actually read, and reviewers can spend their attention on the security
boundaries. A file like [AGENTS.md](AGENTS.md) spells out the rules no change may break.

### 4. Ship early with a few features

I'd get a first version to one or two teams (on-call and IT helpdesk, for example) as early as
possible: read-only, a few sources, and feedback buttons on every answer. Real use shows what
the corpus missed, the feedback grows the corpus, and the next features come from what those
teams actually need, not from a plan. Then I'd add more teams, add writes with approvals, and
open agent creation to every team once checks and reviews have worked well on the first ones.

## What I'd do differently next time

- **Check who can read what before designing.** I designed "read as the asker" first, and only
  noticed while building the chat side that answering in a channel undoes it. Fixing that
  changed the surface, the connector contract and the gateway.
- **Write the attack tests earlier.** While building the provisioner I found that an agent
  named like a person would have gotten a token for that person's chat account. You catch that
  kind of bug by asking "what if this input is hostile?" for each new process as you write it.
- **Build less console and a harder quality suite**, starting from a corpus like the one above.
- **Set up separate database users from day one.** The biggest remaining risk exists because
  every process used the same connection string from the first commit.
- **Load-test with lots of history early.** The missing indexes didn't show up on an empty
  database, and were obvious with a year of data.
