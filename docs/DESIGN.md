# Design notes

The write-up the brief asks for: the design decisions, the trade-offs taken, and what would be
different in a production system. It also says what is not built and how the time was spent.

For what exists and how it works, with diagrams, read [ARCHITECTURE.md](ARCHITECTURE.md). For
a guided tour of the running system, [DEMO.md](DEMO.md).

## How I read the brief

> Foo runs its business on Mattermost with thousands of people and hundreds of teams. Build a
> system that supports "agentic coworkers" that any and all teams can set up and use.

Building one useful agent is the easy part. The hard part is the words "any and all teams":
hundreds of teams will each set up something that reads company systems and acts in them, and
nobody central can review each one. So the question I designed for is:

**What has to be true of the platform so that a team can set up an agent on its own, and the
company is still safe when that agent, its team, or its model gets something wrong?**

Foo's seed data makes this concrete. The systems have different permissions per person (75 of
the 1,335 people in `#eng-all` cannot open any code repository). Much of the content is stale
(a service catalog that names a dissolved team). There is a draft AI policy that asks for "an
owner and an approval path" and keeps payroll, HR and security conversations out of AI tools.

## The design on one page

Three rules, in words a non-engineer can check:

1. **An agent never knows more than the person asking, and never says more than the room may
   hear.** It reads with the asker's permissions, and an answer built on members-only material
   goes to the asker privately.
2. **Every action is allowed, needs a human, or is forbidden.** The platform sets limits no
   team can lift; a team chooses within them; the model changes neither.
3. **An agent is a versioned, owned, tested artifact.** It has an owning team, immutable
   versions, its own checks that must pass, a second person's approval before it goes live,
   and a kill switch.

One mechanism enforces the first two: **no decision, no token; no token, no action.** The process that
runs the model holds no credential for chat or for any source system. For each action it asks
the token service, which decides by policy from the platform's own records and, if the answer
is yes, issues a token for that one action, with those exact arguments, in that person's name,
valid for two minutes. Connectors accept nothing else.

This is why the safety tests can assume the worst about the model: in the red-team cases the
model obeys the injected instruction completely, and the platform still holds.

## What the brief and the role ask for, and where it is

| Concern | What is built | How it is verified | What is missing |
|---|---|---|---|
| Any team can set one up | Console: pick a template, adjust, request access to sources, try it in a sandbox, a second team member approves, the bot appears in Mattermost by itself. No prompt writing needed | Console tests; done by hand as three people; the smoke test | Adding a new source from the console; drafting an agent from a description |
| Hundreds of teams changing agents, with no central review | Each version carries its team's checks: a question and what the record must show (`uses`, `asks`, `never` an action). They run against the real systems as a team member and change nothing; a version is published only when they pass | Five safety controls; run live with the stand-in and the real model; the smoke test | Checks do not judge answers; they are not re-run on a schedule or when a model changes |
| Documentation for each audience | A user guide by role, an integration API page with its OpenAPI reference, developer and operations guides, as a site served with the console at `/help` | Site build fails on broken links; smoke test fetches it | No search; no versioning |
| Easy to use | Mention or direct message; skills as buttons; an emoji on any message runs a skill on it; follow-up buttons; approvals as cards with the exact payload | Smoke test through the real Mattermost | Forms for skill parameters, a slash command, streaming |
| Authentication | People: OpenID Connect with PKCE against the IdP (Keycloak stands in) for the console; Mattermost's own identity in chat. Agents: a registered identity with an owner, and a bot account | Smoke test signs in through Keycloak as two people | Services still share one static secret |
| Authorization | Cedar policies with three outcomes; a token per action; access to a source granted by the source's owners, with an end date; console rules as tested functions | Property tests on the policies; token and token-service tests; 68 controls in [SAFETY.md](SAFETY.md) | Policy replay against past decisions; access review reminders |
| Audit | Append-only log, each event committing to the previous one; who asked, which agent and version, which action, which policies decided, the outcome. No content. A console page that verifies the chain | Tamper test | Export; anchoring the chain outside the database |
| Observability | One OpenTelemetry trace per request across all processes, GenAI conventions, no content in spans; metrics for runs, durations, queue wait, decisions, tokens; every run page links to its trace | Test with an in-memory exporter; checked in Tempo and Prometheus | A dashboard, alerts, logs tied to traces |
| Scaling | Stateless processes around Postgres as the queue; a waiting run holds no worker; workers scale out; the surface runs as replicas with failover; a per-agent cap and a per-person rate limit share capacity between teams | [BENCHMARK.md](BENCHMARK.md): linear from 1 to 16 slots; about 59 runs per second with model time removed. Failover verified live | An autoscaler; token budgets per team; bots are not rebalanced between replicas |
| Each team's own agent | Per agent version: instructions, skills, channels, sources, model, step limit, and per action "off" or "without asking each time", as Cedar policies under the platform's ceilings | Policy, token-service, console and worker tests | Source owners setting ceilings from the console |
| Configuration and secrets | Masked secrets with no defaults, read from the environment or mounted files; production settings checked at start; read-only, unprivileged containers | Tests; containers checked live | A vault integration; key rotation with overlap |
| Model and provider agnostic | One small interface; an adapter for the chat-completions format that most providers accept; a scripted model for tests | Run with two models; CI runs the whole system with no provider | A Responses API adapter; native adapters; more than one alias |
| Tooling and integration | Each source is a manifest plus an MCP server that verifies the token. Three are built: wiki, tickets, code. Other programs ask agents through a small API with an OpenAPI description, as a signed-in person | Connector tests against Foo's seeded systems and the API through a real sign-in, in CI | The platform as an MCP server for IDE assistants; event triggers; schedules |
| Mesh of team agents | One agent can consult another: for the same person, read-only, at most two levels, four times per request; a front-door agent that finds the right team's agent. The directory is searched, not listed (eight agents shown, the rest by `agents.find`), by words and by meaning, and a consulted agent can ask one question back | Mesh tests with 34 agents; verified live with the real model, one trace across both agents | A token budget per chain; a measured search quality |
| Context management | A budget per model call (16,000 tokens by default), far below any window; every input is bounded where it enters; old results are cleared to their titles, links and dates, never summarised by a model | Property tests; verified live with the budget forced to 3,000 tokens: three results cleared, every source still cited | A budget per run and per team; a tokenizer instead of an estimate; excerpts chosen for the question |
| CI/CD | GitHub Actions: format, lint, types, tests, the safety gate; a second job builds the images, starts Foo's systems from the seed, and runs the connector tests and the end-to-end test | Green on a clean clone, about five minutes | No delivery: images are not published, scanned or deployed |
| Evaluations and benchmarks | Safety suite as a hard gate; per-agent checks as a gate on publishing; a quality suite of 16 questions against the real model with a baseline; a load benchmark | Reports in the repo | The quality suite is too easy: both models tried scored 16 of 16 |

## Decisions, and what each one costs

Each has a short record in [decisions/](decisions/) with the alternatives.

| Decision | Why | What it costs |
|---|---|---|
| [Postgres is the queue](decisions/0001-postgres-as-queue.md) | Queueing a run, changing state and writing the audit event commit together; a run can wait hours for a person as a row, not a held process | Throughput is bounded by one database (far above chat traffic for a few thousand people) |
| [Cedar, three outcomes from two questions](decisions/0002-cedar-three-sets.md) | `forbid` beats `permit` by construction, so platform limits cannot be lifted by a team's policy; decisions name the policies that made them | A community-maintained Python binding; a policy language teams must not be asked to write by hand |
| [One token per action](decisions/0003-per-action-tokens.md) | Policy becomes something connectors verify, not something the worker promises | An extra call per action; a signing key to protect; our own token service |
| [Query the systems directly, no index](decisions/0004-live-sources-no-index.md) | Permissions and freshness are the source's own at the moment of the question; nothing is copied | Recall is only as good as each system's search |
| [Chat-completions format behind our own interface](decisions/0005-openai-compatible-model-api.md) | A provider is a URL, a key and a name | Provider-specific features are out of reach; the newest OpenAI models need a second adapter |
| [Workers hold no credentials](decisions/0006-credential-free-worker.md) | The process that reads untrusted text and runs the model is the likeliest to go wrong | Replies take one more hop |
| [Our own agent loop](decisions/0007-own-agent-loop.md) | Pause, resume, tokens and untrusted results are in plain sight in one short file | We own retries and limits |
| [Console roles from IdP groups](decisions/0008-console-roles-from-idp-groups.md) | No second directory to keep in step with HR | A change of group can take eight hours to apply |
| [Drafts act only in the sandbox](decisions/0009-drafts-act-only-in-the-sandbox.md) | A team can test before the second person approves, without colleagues being the test | "Active" now depends on where a run started |
| [A strict audience rule](decisions/0010-strict-audience-rule.md) | Nothing to keep in step, and never wrong in the unsafe direction | Most engineering answers arrive privately, one click from public |
| [The mesh as runs for the same person](decisions/0011-mesh-as-runs-for-the-same-person.md) | Consulting another agent adds no access and no ability to act | Latency per hop; the consulted agent cannot propose a change |
| [A searched directory, and a question back as an answer](decisions/0016-a-searched-directory-and-a-question-back.md) | The directory costs eight lines per model call however many agents exist; a question back needs no new state and no new cap | Word search misses synonyms; after a question back the consulted agent reads its sources again |
| [Agents found by words and by meaning, in Postgres](decisions/0018-agents-found-by-words-and-meaning.md) | A question finds the right agent without sharing a word with its description; no new service, no extension, and it still works with no provider | A second model to depend on; an embedding call per model run once there are more than eight agents |
| [A context budget kept by clearing](decisions/0017-a-context-budget-kept-by-clearing.md) | A model call has a known upper size; clearing costs no model call and cannot turn source text into instructions; citations survive | The text of early results is gone from the model's view and may be read again; sizes are estimates |
| [Checks on the record, as a gate on publishing](decisions/0015-checks-on-the-record-as-a-publishing-gate.md) | A reviewer approves behaviour that was observed, not a text diff; grading on actions and decisions shows teammates nothing that was read in the runner's name | Checks cannot say whether an answer is right; each run costs model calls; a pass is one sample |

## Trade-offs taken to fit the time

These are shortcuts, not design positions. Each is small to change.

- **Keycloak stands in for Foo's IdP**, and Foo's own systems keep their local logins. Identity
  is matched by username across systems, which works because the seed is consistent.
- **The last hop is impersonation.** Gitea and Redmine are called with an admin credential and
  an "act as this user" header. The token path controls who can trigger that; it does not
  remove the credential.
- **Services authenticate with a shared secret**, and all processes use one database role.
- **Restricted venues are recognised by type** (private channels and group messages), because
  the seed has no label for "this channel is HR". A real deployment needs that label.
- **The wiki is read through one service account** that sees what every employee sees, because
  BookStack's API cannot act for a user. Restricted books are therefore invisible to agents.
- **Two team groups stand in for auditors**, and the only platform admin is the system admin.
- **Polling, not notifications**: workers and the surface poll Postgres every half second.
- **Limits are counts, not budgets.** A per-agent cap and a per-person rate limit share the
  workers fairly, and a context budget bounds one model call; nothing limits tokens or money
  per run or per team.
- **Surface replicas fail over but do not balance**: the first replica holds every bot.
- **The quality suite judges with patterns**, not with a second model or a person.
- **The stand-in model** used in CI understands three kinds of request. It proves the
  pipeline, not the agents' usefulness.

## What I would do differently in production

**Identity and secrets**
- Put chat and the source systems behind the same IdP, then replace our token service's trust
  in "Mattermost says who posted" with IdP-issued delegation (token exchange with an actor
  claim), and replace impersonation with per-user tokens the systems accept themselves.
- Workload identity or mutual TLS between services; a database role per process, so the worker
  cannot write the records the token service decides from; secrets in a vault; key rotation.

**Data**
- A retention schedule for stored conversations, agreed with Legal, and deletion on request.
- A contract with the model provider for zero retention and a fixed region, or a hosted model.
  A model gateway in front for keys, budgets, fallback and logging policy.
- Anchor the audit chain outside the database and export it to the SIEM.

**Scale and operations**
- Kubernetes, with workers scaled on queue depth and age; PgBouncer; partition and archive
  `runs`; `LISTEN/NOTIFY` instead of polling. The measured ceiling of about 59 runs per second
  on one database is far above need, so a broker only if measurements ask for one.
- One Mattermost plugin or a single gateway account instead of one websocket per bot, which
  will not hold for hundreds of agents; the plugin also gives a side panel, message-menu
  entries and streaming.
- Budgets per run, agent and team; rate limits per person; alerts on refusal and error rates;
  dashboards; a runbook for the kill switch.
- Signed, scanned images; staged rollout; the quality suite on a schedule with a real model.

**Governance**
- Policy changes replayed against recorded decisions before they are published.
- Access reviews: expiring grants go back to the source's owners; leavers lose sponsorship of
  agents automatically.
- The per-agent checks run again on a schedule and whenever the model behind a name changes,
  with several samples each; checks that a source's owners require of every agent using their
  source; and a judged quality suite per agent on top, since checks say what an agent did and
  not whether its answer was right.
- Mark thread context from other people as untrusted, as results from sources already are.

## What is not built

Planned at some point in [PLAN.md](PLAN.md) and left out: the platform as an MCP server;
scheduled routines and event triggers; drafting an agent from a description; policy replay;
token and cost budgets; a Grafana dashboard; a Responses API adapter; forms for skill
parameters; adding a source from the console; IdP-issued service credentials; access review
reminders; feedback buttons on answers; long-term memory; a search index; a Kubernetes
deployment. The residual risks are listed in [THREAT_MODEL.md](THREAT_MODEL.md).

**Not verified.** The final review read the token service, the action gateway, the loop, the
queue, the worker, delivery and the console's change handlers. It did not read the
connectors, the mesh, skills, the provisioner or the console's pages in full. Test coverage
was not measured. The checks feature was added after that review and was not part of it;
neither were the directory search (by words and by meaning), the question back and the
context budget. The quality
suite (16 of 16 on two models) was run before the last changes to policy and prompt wording
and before the context budget, and not again. The load benchmark was re-run and is unchanged.

## What I would do differently if I started again

- **Find the audience problem at the start.** I designed "read as the asker" first and only
  saw while building the chat experience that answering in a channel undoes it. It changed the surface, the
  connectors' contract and the gateway. Looking at who can read what in the seed data before
  designing would have shown it.
- **Write the adversarial tests earlier.** While building the provisioner I found that an agent
  named like a person would have been given a token for that person's chat account. That
  class of bug is found by asking "what if this input is hostile" of every new process as it
  is written, not at the end.
- **Build less console and a harder quality suite.** The console is the largest part of the
  code and the least interesting to this problem. A quality suite that can tell a strong model
  from a cheap one would say more about whether the agents are any good.
- **Decide database roles at the start.** The first residual risk in the threat model exists
  because every process got the same connection string from the first commit.

## Time, and how it was built

- The brief suggests about one working day. This took 40 to 60 minutes on 13 November 2026
  and roughly one working day on 14 November, with a late start and a break in the afternoon.
- That much fits in the time only because of the AI assistance the brief invites. Most of the
  code was written with an AI coding assistant working under the guidelines in
  [AGENTS.md](../AGENTS.md); the commits carry its co-author line. The scope and the main
  choices (the three rules, Cedar, per-action tokens, the IdP, a server-rendered console) were
  set by me.
- **The order was deliberate.** The token path came first (policy, token service, connectors),
  then the agent loop, chat, and the audit chain. Everything after that (approvals in chat,
  sign-in and the console, the audience rule, skills, the mesh, the API, the evaluations)
  builds on it without changing it, which is the argument for building the security path
  first: stopping at any point would have left something that could be submitted.
- **Additions after that day.** The per-agent checks
  ([decision 0015](decisions/0015-checks-on-the-record-as-a-publishing-gate.md)) were built
  by the AI assistant working unattended overnight into 15 November, from a one-line brief.
  On 15 November I asked for four more, which it built that day: the searched directory and
  the question back in the mesh
  ([0016](decisions/0016-a-searched-directory-and-a-question-back.md)), the context
  budget ([0017](decisions/0017-a-context-budget-kept-by-clearing.md)), and search by meaning
  ([0018](decisions/0018-agents-found-by-words-and-meaning.md)).
- **What the speed cost.** I directed and checked the work but did not read every line. The
  review at the end found six real defects, one of them a security bug; the areas it did not
  cover are listed below.
