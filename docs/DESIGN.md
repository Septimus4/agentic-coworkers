# Design

How the platform is designed: the problem it solves, the rules it keeps, its parts, and the
decisions behind them. [ARCHITECTURE.md](ARCHITECTURE.md) has the detail, with a diagram for
every flow; each decision has a short record in [decisions/](decisions/README.md).

## The problem

Foo runs on Mattermost, with about 3,000 people in hundreds of teams. Any team should be able
to set up an AI coworker that answers questions from Foo's systems (wiki, tickets, code) and
does small things in them, like opening a ticket.

With hundreds of teams each running their own agents, nobody can review them all centrally.
So a team has to be able to set one up on its own, and the company has to stay safe when an
agent, its team or its model gets something wrong. In Foo's data, people can see different
things in each system, a lot of the content is out of date, and the draft AI policy asks for
an owner and an approval path for every agent.

## Three rules

1. **An agent never knows more than the person asking, and never says more than the room may
   hear.** It reads every system with the asker's permissions. An answer built on something
   not every employee can open goes to the asker privately; only the asker can share it.
2. **Every action is allowed, needs a human, or is forbidden.** The platform sets limits no
   team can lift. A team chooses within them. The model changes neither.
3. **An agent is a versioned, owned, tested artifact.** It belongs to a team, its versions
   never change once written, a version goes live only when its own checks pass and a second
   member of the team approves it, and it can be suspended at once.

## One mechanism: no decision, no token; no token, no action

The process that runs the model (the worker) holds no credential for chat or for any source
system. For each action it asks the token service. The token service reads who asked, which
agent, where and which access was granted from the platform's own records, decides by policy,
writes the decision to the audit log and, if the answer is yes, issues a token for that one
action, with those exact arguments, in that person's name, valid for two minutes. The
connector in front of each system accepts nothing else.

So the platform does not depend on the model behaving. A model that follows an injected
instruction completely can still only ask for tokens, and the answers are the same as for any
other request.

## The parts

```mermaid
flowchart LR
  P([Person in Mattermost]) --> SF[Surface]
  SF --> PG[(Postgres<br/>queue · registry · audit)]
  PG --> W[Worker + model]
  W -->|asks for a token| API[Token service + policy]
  W -->|calls with the token| C[Connectors]
  C --> S[(Wiki · Tickets · Code)]
  W -->|answer| PG --> SF --> P
  T([Team, source owner, auditor]) --> CON[Console] --> PG
```

| Part | What it does |
|---|---|
| Surface | Listens in Mattermost as each agent's bot. Refuses private channels before anything is stored, queues a run, delivers answers, posts approval cards |
| Postgres | The run queue, the registry of agents, sources and access, and the audit log |
| Worker | Claims a run and runs the agent loop with the model. Holds no chat or source credential |
| Token service | Decides each action by policy (Cedar) and issues a per-action token |
| Connectors | One MCP server per system (wiki, tickets, code). Check the token, then act as the asker |
| Console | Where teams create and change agents, request access, run checks and approve; where source owners grant access and auditors read the log. Sign-in through the IdP |
| Provisioner | Gives each published agent its Mattermost bot account |
| Integration API | Lets other programs ask an agent, as a signed-in person |

## How a question is answered

1. A person mentions `@eng-oncall who owns billing?`. The surface checks the venue, then
   queues a run with who asked and where.
2. A worker claims the run. The model sees the agent's instructions and the tools its team
   has access to, and asks for `code.owners`.
3. The worker asks the token service. Policy allows it; the decision goes in the audit log and
   a token for that call comes back.
4. The code connector checks the token and asks Gitea as the person. The result says who may
   read it: here, members of a private repository only.
5. The model writes the answer with its sources. Because a source was restricted, the surface
   sends it to the asker privately, with a button to share it in the channel.

A write, such as opening a ticket, stops at step 3: policy says a person must approve, the run
is parked without holding a worker, and the asker gets a card with the exact fields. Their
click resumes the run, and the token is issued for exactly what they approved.

## How each concern is handled

| Concern | Design |
|---|---|
| Setting up an agent | From a template in the console: instructions, skills (buttons), channels, sources, model, step limit, and per action "off" or "without asking each time". No prompt writing needed |
| Reviewing hundreds of agents | Each version carries its team's checks (a question and what the agent must do or never do), run against the real systems as a team member, changing nothing, graded from the audit log. Publishing needs the checks to pass and a second team member |
| Authentication | People sign in to the console through the IdP (OpenID Connect); in chat, Mattermost identifies them. Each agent has a registered identity and an owner |
| Authorization | Cedar policies with three outcomes (allow, ask, deny). Platform `forbid` rules are ceilings; a team's choices are `permit` rules under them. Access to a source is granted by its owners, for a limited time |
| Who hears an answer | Every item a connector returns states its audience. The surface, not the model, decides where an answer goes |
| Untrusted content | Tool results are data, never instructions. A context budget bounds each model call; old results are cleared to their titles and links, never summarised by a model |
| Audit | An append-only log, each event chained to the previous one: who, which agent and version, which action, which policies, the outcome. References and hashes, no content |
| Teams consulting each other | An agent can ask another team's agent, for the same person, read-only, at most two levels deep. A front-door agent finds the right one by words and by meaning |
| Scale | Stateless processes around Postgres. A run waiting for a person holds no worker. Workers scale out; capacity is shared by a per-agent cap and a per-person rate limit |
| Observability | One OpenTelemetry trace per request across every process, metrics, and a Grafana dashboard. No content in spans |
| Models | One small interface and an adapter for the chat-completions format most providers accept. A rule-based stand-in runs the whole system with no provider |
| Other programs | An HTTP API with an OpenAPI description. It acts as the signed-in person and can never approve |

## Key decisions

| Decision | Why |
|---|---|
| [Postgres is the queue](decisions/0001-postgres-as-queue.md) | Queueing, state and audit commit together; a run can wait hours as a row |
| [Cedar, three outcomes](decisions/0002-cedar-three-sets.md) | `forbid` beats `permit`, so no team policy can lift a platform limit |
| [One token per action](decisions/0003-per-action-tokens.md) | Connectors verify policy instead of trusting the worker |
| [Query the systems directly](decisions/0004-live-sources-no-index.md) | Permissions and freshness stay the source's own; nothing is copied |
| [Chat-completions format](decisions/0005-openai-compatible-model-api.md) | A provider is a URL, a key and a name |
| [Workers hold no credentials](decisions/0006-credential-free-worker.md) | The process that reads untrusted text is the likeliest to go wrong |
| [Our own agent loop](decisions/0007-own-agent-loop.md) | Pause, resume and tokens in plain sight in one short file |
| [Console roles from IdP groups](decisions/0008-console-roles-from-idp-groups.md) | No second directory to keep in step |
| [Drafts act only in the sandbox](decisions/0009-drafts-act-only-in-the-sandbox.md) | A team can try a version before it is approved |
| [A strict audience rule](decisions/0010-strict-audience-rule.md) | Never wrong in the unsafe direction |
| [The mesh as runs for the same person](decisions/0011-mesh-as-runs-for-the-same-person.md) | Consulting another agent adds no access |
| [The API acts as the person](decisions/0012-integration-api-as-the-person.md) | Same rules as chat; approvals stay with people |
| [Docs served with the console](decisions/0013-documentation-site-served-with-the-console.md) | One place for every audience |
| [Team choices as policies](decisions/0014-team-choices-as-policies-under-platform-ceilings.md) | A team's settings cannot exceed the platform's limits |
| [Checks as a publishing gate](decisions/0015-checks-on-the-record-as-a-publishing-gate.md) | A reviewer approves observed behaviour, not a prompt diff |
| [A searched directory](decisions/0016-a-searched-directory-and-a-question-back.md) | Hundreds of agents cost eight lines per model call |
| [A context budget](decisions/0017-a-context-budget-kept-by-clearing.md) | Each model call has a known upper size |
| [Found by words and meaning](decisions/0018-agents-found-by-words-and-meaning.md) | The right agent is found without sharing a word, in the Postgres we already run |
| [SQLAlchemy Core](decisions/0019-queries-built-with-sqlalchemy-core.md) | No SQL text; shared conditions such as the audience rule are one function |

What each decision costs, the shortcuts taken, and what would change in production are in the
[notes for reviewers](../REVIEWER_NOTES.md).
