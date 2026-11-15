# Architecture

This page describes what is **built and running today**. The full target and the reasoning
behind it are in [PLAN.md](PLAN.md); individual decisions are in [decisions/](decisions/).
Keep this page in step with the code: a change that alters a diagram here updates it in the
same commit.

## The three rules

1. An agent never knows more than the person asking, and never says more than the room may hear.
2. Every action is allowed, needs a human, or is forbidden. The platform sets the ceiling, the
   team chooses within it, the model changes neither.
3. An agent is a versioned, owned, tested artifact.

One mechanism enforces rules 1 and 2: **no decision, no token; no token, no action.** Rule 3
has a gate of its own: a version goes live only when [its checks pass](#checks-an-agents-own-tests)
and a second member of its team approves it.

## Processes and what each one holds

```mermaid
flowchart LR
  subgraph Foo["Foo Corp (unchanged)"]
    MM[Mattermost]
    RM[Redmine]
    GT[Gitea]
    WK[BookStack]
  end

  IDP["Corporate IdP<br/>Keycloak stand-in<br/>people · team groups"]
  HUM(["People, in a browser"])

  subgraph Platform["Coworkers platform"]
    SF["Surface<br/><i>holds: bot tokens</i>"]
    PV["Provisioner<br/><i>holds: Mattermost bot-admin credential</i>"]
    API["API: console + token service<br/><i>holds: signing key, IdP client secret</i>"]
    W["Worker ×N<br/><i>holds: model key only</i>"]
    CT["tickets connector<br/><i>holds: Redmine admin key</i>"]
    CC["code connector<br/><i>holds: Gitea admin token</i>"]
    CW["wiki connector<br/><i>holds: read-only wiki token</i>"]
    PG[("Postgres<br/>registry · queue · outbox · audit")]
  end

  LLM["Model endpoint<br/>OpenAI-compatible"]

  HUM -->|"console"| API
  HUM -.->|"sign in"| IDP
  API -.->|"OIDC code flow"| IDP
  PV -->|"create bot, join channels"| MM
  PV -->|"encrypted bot token"| PG
  MM <-->|"WebSocket per bot, REST"| SF
  SF -->|"enqueue run"| PG
  PG -->|"claim run"| W
  W -->|"reply via outbox"| PG
  PG -->|"deliver"| SF
  W --> LLM
  W -->|"1 · ask for a token"| API
  API -->|"decide, audit"| PG
  W -->|"2 · call with token"| CT & CC & CW
  CT & CC & CW -.->|"fetch public keys"| API
  CT -->|"as the user"| RM
  CC -->|"as the user"| GT
  CW -->|"service account"| WK
```

Credentials are split so that no single process can act alone:

| Process | Holds | Cannot do |
|---|---|---|
| Surface | Bot tokens (encrypted at rest), button-signing key | Call a model or any source system. It alone decides where an answer is posted |
| Worker | Model API key, a service secret for the API | Post to chat, sign tokens, approve its own requests, reach a source without a token |
| API / token service / console | Token signing key, button-signing key, IdP client secret, session key | Reach chat or source systems |
| Provisioner | Mattermost credential for managing bots, key that encrypts bot tokens | Call a model, sign tokens, reach a source system |
| Connector | One system's credential | Act without a valid token for itself, that action and those arguments |

## Life of a question

```mermaid
sequenceDiagram
  autonumber
  actor U as lee.kowalski
  participant MM as Mattermost
  participant SF as Surface
  participant PG as Postgres
  participant W as Worker
  participant M as Model
  participant STS as Token service
  participant C as code connector
  participant GT as Gitea

  U->>MM: @eng-oncall who owns billing?
  MM-->>SF: posted event (bot mentioned)
  SF->>SF: venue check: open channel
  SF->>PG: INSERT run (unique event key)
  SF->>MM: 👀 reaction
  W->>PG: claim run (SKIP LOCKED, lease)
  W->>M: system prompt + question + tool list
  M-->>W: tool call code.owners(service=billing)
  W->>STS: token for run, call, action, arguments
  STS->>PG: read run, agent, grant · decide (Cedar) · audit
  STS-->>W: JWT sub=lee, act=agent, aud=code, scope=code.owners
  W->>C: MCP call with the token
  C->>C: verify signature, audience, expiry, scope, argument hash
  C->>GT: GET CODEOWNERS with Sudo: lee.kowalski
  GT-->>C: file
  C-->>W: result with URL and last-updated date
  W->>M: result (marked as untrusted data)
  M-->>W: answer with sources
  W->>PG: outbox reply · run done
  SF->>PG: take outbox row
  SF->>SF: audience rule: the repository is members-only
  SF->>MM: answer as a direct message to lee, notice in the thread
```

Had the answer used only sources open to all staff, the last step would post it in the thread
(see [Who hears the answer](#who-hears-the-answer)).

In a restricted channel the flow stops at step 3: the surface posts a fixed refusal, writes an
audit event without content, and creates no run. No model is called. The same happens, with
a reply that names where to ask instead, in an open channel the agent's version does not list:
Mattermost adds every bot to its default channels (`town-square`, `off-topic`), so being a
member of a channel does not mean the team chose it.

## The token path

```mermaid
flowchart TD
  A["Worker: run_id, call_id, action, arguments"] --> B{"Run exists<br/>and is running?"}
  B -- no --> D1["Denied"]
  B -- yes --> C["Load from platform records:<br/>asker, agent status, venue,<br/>source, grants, approvals"]
  C --> E{"Cedar: approved = false"}
  E -- allow --> T["Mint token<br/>sub · act · aud · scope · args hash · 120 s"]
  E -- deny --> F{"Cedar: approved = true"}
  F -- deny --> D2["Denied, naming the policy"]
  F -- allow --> G{"Human approved these exact<br/>arguments, or a standing grant?"}
  G -- yes --> T
  G -- "declined" --> D3["Denied: declined by …"]
  G -- "not yet" --> P["Needs approval<br/>run is parked"]
  T --> AU["Audit: decision + token.issued"]
```

The worker sends only identifiers. Who asked, where, and what the agent may use are read from
the platform's own tables, so a worker cannot claim wider access for itself.

## Who hears the answer

Rule 1 has two halves. The token path covers the first: an agent reads sources as the person
asking. This covers the second: what it then says must not reach people who could not have
read it themselves. Foo's data makes this concrete: `#eng-all` has 1,335 members, and 75 of
them have no access to the code repositories or to the `eng` ticket project.

```mermaid
flowchart TD
  R["Connector returns items, each marked<br/>audience: everyone | restricted"] --> G["Action gateway records it per result<br/>(no mark, or mark cut off: restricted)"]
  G --> D{"Surface, at delivery:<br/>did the run use anything restricted,<br/>or continue a run that did?"}
  D -- "no" --> T["Post in the thread,<br/>with skill buttons"]
  D -- "asked in a direct message" --> T
  D -- "yes, asked in a channel" --> P["Direct message to the asker<br/>+ one-line notice in the thread"]
  P --> S{"Asker clicks<br/>Share in #channel"}
  S -- "yes" --> A["Posted in the thread under their name<br/>audit: answer.shared"]
```

- **Who marks.** Each connector, from the source system: a Redmine project that is not public,
  a private Gitea repository, are `restricted`. The wiki account sees only what all staff see,
  so its items are `everyone`.
- **Who decides.** The surface, from what the gateway recorded, not the model and not the
  worker's reply. Approval cards follow the same rule, since their arguments may quote what was
  read.
- **It carries over.** A run started from a button under a private answer inherits "restricted",
  even if it reads nothing itself, and only the original asker can start it.
- **A person can widen the audience, the agent cannot.** "Share" is the asker's decision, taken
  under their name and audited. See [decision 0010](decisions/0010-strict-audience-rule.md).

## Skills: asking without writing a prompt

A skill is a label, an instruction and optionally an emoji, stored on the agent version. It is
only a shorter way to ask: the run acts as the person who triggered it and goes through the
same policy, approvals and audience rule.

| Trigger | What happens |
|---|---|
| Mention the agent with no question (or "help") | It replies with its description and one button per skill. No model is called |
| A button under an answer, or in that menu | A new run continues the earlier one: same thread, the earlier question and answer as context, acting as whoever clicked |
| The skill's emoji on any message (🎫 on an incident report) | A run about that message, acting as the person who reacted, not its author. Refused in restricted channels like a mention |

Buttons carry a signature over what they stand for, made with the key only the surface and
the API hold; Mattermost keeps the button's context on the server. One callback endpoint
serves approvals, skills and sharing, and a signature for one kind cannot be used for another.

## The mesh: one team's agent consulting another's

Hundreds of teams means hundreds of agents, and people rarely know which one to ask. Any live
agent can consult any other with `agents.ask(agent, question)`, and `@foo` is a front door
that does nothing else. This is a real question asked of `@foo` (one trace, 11 seconds):

```mermaid
sequenceDiagram
  autonumber
  actor U as lee.kowalski
  participant F as foo (front door)
  participant STS as Token service
  participant PG as Postgres
  participant D as deal-desk
  participant W as wiki connector

  U->>F: a customer wants 15% off and a custom SLA, who approves?
  F->>STS: agents.ask(deal-desk, question)
  STS->>STS: policy: depth, no loop, budget, deal-desk is live
  STS->>PG: new run for deal-desk · subject lee · chain [foo] · audit
  STS-->>F: asked, the answer will arrive
  Note over F: foo's run is parked (waiting_agent), no worker held
  D->>STS: wiki.search, wiki.read
  STS-->>D: tokens: sub = lee, act = deal-desk ← foo
  D->>W: read the Contract Playbook
  D->>PG: answer into foo's action ledger · wake foo's run
  F->>U: "From deal-desk: VP approval for the discount, Legal review for the SLA" + source
```

What makes it safe to leave open by default:

| Property | How |
|---|---|
| Consulting cannot widen access | The consulted agent runs for the same person: the subject of every token is still the human, and the calling agents are recorded in the token's `act` chain. It can say nothing the person could not have got by asking it directly |
| Nobody acts through a middleman | A consulted agent only reads (`platform.mesh.consulted-agents-read-only`), whatever its team permits and whatever anyone approved. Each change has one agent and one person behind it |
| It cannot run away | Depth 2, no agent twice in a chain, at most four consultations per request: three platform `forbid` policies |
| The audience rule still holds | The answer carries whether the consulted agent read anything restricted, so the asking agent's reply is delivered accordingly |
| Each team keeps its own rules | The consulted agent runs its own live version, with its own sources and grants. The caller passes a question, nothing else |

The asking run does not hold a worker while it waits: it parks like a run waiting for a human,
and the answer is written into its action ledger exactly where a connector's result would be.

**Finding the right agent among hundreds.** The directory is retrieved, not listed. An agent
is shown the eight live agents that fit the question best. When there are more than eight,
it also gets `agents.find(query)` to search the rest in its own words. Searching is an
action like any other: policy decides it and the audit log records it; the worker then runs
the search in the registry. The cost in each model call is eight lines however many agents
exist.

Agents are ranked two ways, and the rankings are merged:

```mermaid
flowchart LR
  Q["Question, or the words<br/>given to agents.find"] --> W["By words<br/>Postgres full-text search:<br/>names, ids, exact terms"]
  Q --> E["Embedding model"] --> M["By meaning<br/>cosine against one vector<br/>per live agent"]
  W --> F["Merged by reciprocal rank:<br/>found both ways comes first"]
  M --> F
  F --> T["The eight best"]
  P["Agent published or changed"] -.->|"embedded at the next search,<br/>in the same call as the question"| I[("agent_index")]
  I --> M
```

| | By words | By meaning |
|---|---|---|
| Finds | "billing", "eng-oncall", the exact term | "I cannot reach internal sites remotely" → the VPN agent |
| Made from | Name, channel, purpose, skills, the team's check questions | The same text, as one vector per agent (256 numbers) |
| Needs | Nothing | An embedding model: one call of about 0.2 s per model run |
| Without a provider | Works | Skipped: words alone |

Both live in the platform's Postgres: a table of arrays and an SQL function, compared
exactly (16 ms for 334 agents). The index keeps itself: a new or changed agent is embedded
by the first search after it, so there is no publish hook and the model key stays in the
worker. With eight agents or fewer the whole directory is shown and nothing is embedded.
Sources (wiki, tickets, code) are not indexed by the platform: they keep their own search,
run as the asker, because a copy of their content would need a copy of their permissions.
See [decision 0018](decisions/0018-agents-found-by-words-and-meaning.md).

**A question back.** A consulted agent that lacks one fact only the asker has replies with a
question instead of guessing. That ends its run; nothing waits half-done.

```mermaid
sequenceDiagram
  autonumber
  actor U as lee.kowalski
  participant F as foo (front door)
  participant D as deal-desk
  U->>F: can we give this customer the discount they asked for?
  F->>D: agents.ask (consultation 1 of 4)
  D->>D: reads the Contract Playbook: the rule depends on the percentage
  D-->>F: QUESTION: what discount percentage did the customer ask for?
  Note over D: run done. The question carries the audience of what was read
  alt foo knows it from the thread
    F->>D: agents.ask, the full question with the fact (consultation 2)
    D-->>F: answer
  else foo does not know
    F->>U: Deal Desk needs to know: what percentage?
    U->>F: 15% (a reply in the thread starts a new run, which sees the thread)
    F->>D: agents.ask, the full question
    D-->>F: answer
  end
  F->>U: answer, and which agent it came from
```

A question back is handed over exactly like an answer: into the asking run's ledger, with the
audience of what the consulted agent had read. Answering it is a new consultation under the
same cap of four, so two agents cannot keep each other busy. The consulted agent starts again
on the second consultation and reads its sources a second time: more tokens, no state to
clean up. See [decision 0016](decisions/0016-a-searched-directory-and-a-question-back.md).

## Context: what a model call may hold

A model answers worse, slower and at a higher price as its conversation grows, long before
the window is full. So the platform treats context as a budget, not as free space: every
model call may hold `RUN_CONTEXT_TOKENS` (16,000 by default), a small fraction of any window,
and each thing that enters a call has a bound of its own.

| What enters a model call | How it is kept small |
|---|---|
| Platform rules and the team's instructions | Fixed text; one agent, one job |
| The thread the question was asked in | Its last 12 messages, at most 1,000 characters each |
| Tool definitions | Only the sources the agent holds a grant for, minus what its team turned off |
| The directory of other agents | The eight that fit the question, by words and by meaning; the rest by `agents.find` |
| A search result | Up to ten items with a 300-character excerpt each: the agent reads what it picks |
| A page, a file, a ticket | Capped by the connector (8,000 and 6,000 characters), then at 12,000 by the gateway |
| What a consulted agent read | Stays in that agent's run: the asker's conversation holds its answer only |
| Earlier results of the same run | Cleared, oldest first, when the call would exceed the budget |
| Earlier runs | Nothing is carried over: the thread is the memory, and people can read it |

```mermaid
flowchart LR
  H["Conversation so far"] --> F{"Over the budget?"}
  F -- no --> M["Model call"]
  F -- yes --> C["Clear the oldest results:<br/>long text goes; ids, titles,<br/>links and dates stay"]
  C --> M
  M --> T["Tool call through the gateway"]
  T --> R["New result, in full"] --> H
  T -.-> L[("Action ledger:<br/>every result in full,<br/>with its audience")]
```

- **Clearing, not summarising.** A cleared result keeps every field of 160 characters or
  less, so the agent can still cite it (title, link, date) and read it again. No model writes
  a summary: clearing costs no call and cannot put text from a source into the conversation
  in the model's own voice. What is left stays inside the block marked as untrusted data.
- **The latest result is never cleared**, so a call can go over the budget by one result at
  most (12,000 characters). Nor is the answer of a consulted agent: it is already the short
  form of what that agent read, and asking again would cost a consultation.
- **In batches.** Clearing goes down to three quarters of the budget, so the start of the
  conversation stays identical for several calls and the provider's prompt cache keeps
  working.
- **The estimate corrects itself.** Size is estimated from characters, then scaled by the
  token count the provider reported for the previous call.
- **The record is untouched.** Results are kept in full in the action ledger, and who may
  hear an answer is read from the ledger, never from the conversation: a run whose results
  were cleared is still restricted.
- **Visible.** A run's page shows its largest model call and how many results were cleared;
  each `chat` span carries the estimate next to the provider's count; the metric
  `coworkers.context.results_cleared` counts clearings.

Measured: the recorded runs took a median of 2,300 input tokens over a whole run and 13,600
at most, so the default budget rarely acts. With the budget forced down to 3,000, a question
that needed twelve reads had three results cleared, its largest call was 3,700 tokens, and
the answer still cited every source with its date. Limits: the budget is per model call, not
per run or per team; excerpts are the start of a page, not the passage that fits the
question. See [decision 0017](decisions/0017-a-context-budget-kept-by-clearing.md).

## The integration API: other programs asking, as a person

A script, a CLI or an IDE assistant can ask an agent through `/api/v1`
([API.md](API.md), [openapi.json](openapi.json)). It is a second surface next to chat, built
on the same run pipeline.

```mermaid
sequenceDiagram
  participant P as Program
  participant I as IdP
  participant A as API (/api/v1)
  participant Q as Postgres
  participant W as Worker
  P->>I: sign in the person (device flow or code flow, PKCE)
  I-->>P: access token, audience = this API
  P->>A: POST /agents/{id}/runs + token
  A->>A: verify signature, issuer, audience, expiry
  A->>Q: run (principal = the person, venue.surface = api)
  W->>Q: claim, run, answer (same policy and tokens as chat)
  P->>A: GET /runs/{id}
  A-->>P: status, answer (to that person only)
```

- The caller is whoever the IdP's access token names. A token for another service, an ID
  token or an expired one is refused.
- The run is an ordinary run. It reads as that person, and every action is decided the same
  way. The surface never delivers it to chat (`venue.surface = "api"`).
- A run is returned only to the person it ran for; for anyone else it does not exist.
- **The API cannot approve.** A run that wants to change something waits, and says where the
  person decides (the console, or chat). See
  [decision 0012](decisions/0012-integration-api-as-the-person.md).

## Approving an action

```mermaid
sequenceDiagram
  autonumber
  actor U as lee.kowalski
  participant MM as Mattermost
  participant SF as Surface
  participant API as API
  participant PG as Postgres
  participant W as Worker
  participant STS as Token service
  participant C as tickets connector

  W->>STS: token for tickets.create(args)
  STS-->>W: needs approval (policy says ask)
  W->>PG: outbox approval card · run waiting_approval
  Note over W: worker is free
  SF->>MM: card with the exact arguments and signed buttons
  U->>MM: clicks Approve
  MM->>API: POST /mattermost/actions (user, signed context)
  API->>API: verify button signature · clicker is the named approver
  API->>PG: approval approved · audit · run queued
  API-->>MM: replace card with "approved by lee.kowalski"
  W->>PG: claim run, load conversation
  W->>STS: token for the same call and arguments
  STS-->>W: JWT bound to the approved argument hash
  W->>C: create ticket
  C-->>W: ticket #653, created as lee.kowalski
  W->>PG: outbox reply · run done
```

Buttons are signed with a key held only by the surface and the API. A worker cannot forge a
click, and a click by anyone other than the named approver is answered with a private notice
and changes nothing. "Approve, and allow for 30 days" writes a standing grant for that person,
agent and action: it never covers a run in someone else's name, and the person can end it in
the console. A policy ceiling can still demand a fresh decision every time
(`context.approved_now`).

## Run states

```mermaid
stateDiagram-v2
  [*] --> queued: surface accepts an event
  queued --> running: worker claims (lease)
  running --> running: heartbeat renews lease
  running --> queued: lease expires (worker died)
  running --> waiting_approval: an action needs a human
  waiting_approval --> queued: approval decided
  running --> waiting_agent: another agent was consulted
  waiting_agent --> queued: it answered
  running --> done: answer written to outbox
  running --> failed: error, or 3 attempts used
  done --> [*]
  failed --> [*]
```

A run waiting for a human holds no worker. Its conversation is stored in `run_steps`, so any
worker can continue it. Writes are recorded in `actions` before they are sent, so a retried run
never repeats one; if a worker died mid-write, the outcome is reported as unknown.

## The console and who may do what

People sign in to the console through the corporate IdP (OpenID Connect, authorization code
flow with PKCE, confidential client). Keycloak stands in for Okta or Entra; bootstrap loads
Foo's 3,021 people and 300 team groups into it, standing in for the HR directory.

```mermaid
sequenceDiagram
  autonumber
  actor P as ada.lopez (browser)
  participant C as Console (API)
  participant K as IdP (Keycloak)
  participant PG as Postgres

  P->>C: GET /agents (no session)
  C-->>P: redirect to the IdP with state, nonce, PKCE challenge
  P->>K: sign in (password, MFA: the IdP's business)
  K-->>P: redirect back with a code
  P->>C: GET /auth/callback?code
  C->>K: exchange code + PKCE verifier + client secret
  K-->>C: ID token (signed): who, and their groups
  C->>C: verify signature, issuer, audience, expiry, nonce
  C->>PG: store session: user, groups, CSRF token · audit
  C-->>P: cookie with a random session id (HttpOnly, SameSite=Lax)
  P->>C: later: POST a change, with the CSRF token
  C->>PG: load session, check the rule, change + audit in one transaction
```

Roles are not stored in the platform: they are the IdP groups read at sign-in, and a session
lasts 8 hours at most, so a mover or leaver loses access when the IdP says so. The rules live in
[`console/access.py`](../src/coworkers/console/access.py) and are checked twice: to decide what
a page offers, and again in the handler that makes the change.

| Who (from IdP groups) | May |
|---|---|
| Anyone at Foo | See the directory of live agents; see their own runs, with content; decide actions agents ask to take in their name |
| Member of an agent's team | Change it (a new version), try any version in the sandbox, ask for access to sources, suspend and resume it, end its access, see its runs **without content** |
| A second member of that team | Approve a version, which publishes it. Never the author |
| Member of the team that owns a source | Approve access for 30, 90 or 365 days, decline, end it. Never the person who asked |
| Auditor | Read the audit log and verify its chain; see every run without content |
| Platform admin | Suspend any agent, end any access, read the audit log. The role adds no right to publish a version or grant access; an admin on a team has that team's rights (the seeded `admin` is on every team) |

Two rules recur. **Separation of duties**: nobody approves what they asked for, in code and as
a database constraint. **Content follows the asker**: an agent reads sources with the asker's
permissions, so what it read is shown to the asker only; the agent's team, auditors and admins
see that a run happened, what it did and which policy allowed it, never what was said.

### Life of an agent

```mermaid
stateDiagram-v2
  [*] --> draft: a team member creates it from a template
  draft --> draft: ask for sources · owners approve · try it in the sandbox
  draft --> published: its checks pass and a second team member approves version 1
  published --> published: new version, checks pass, approved by a second member
  published --> suspended: kill switch (team or platform admin)
  suspended --> published: resume
  published --> retired
  suspended --> retired
```

`retired` exists in the schema and hides an agent from every page, but nothing in the console
or the API sets it yet.

- **Versions are immutable.** A change is a new version; the live one keeps running until a
  second team member approves the new one.
- **A draft can be tried before anyone approves it**, in the console sandbox only: the run acts
  as the tester, with the sources already granted, and writes still ask first. Nothing reaches
  chat. See [decision 0009](decisions/0009-drafts-act-only-in-the-sandbox.md).
- **Publishing needs nobody in Mattermost.** The provisioner sees the published agent, creates
  its bot account, stores the token encrypted and adds the bot to its open channels; the surface
  starts listening within seconds, and serves only those channels and direct messages. An agent can never take the name of a person's account.
- **Suspending is immediate.** The surface stops listening and the token service refuses every
  action (`platform.floor.agent-not-active`), including for runs already in progress.
- **"Waiting for you"** is one page with everything a person must decide: actions in their
  name, access requests for their team's sources, and teammates' versions to review.

### Checks: an agent's own tests

Rule 3 says an agent is a tested artifact. A second person reading a changed prompt cannot
tell what the change does, so each version carries its own tests, written by its team, and
they gate publishing ([decision 0015](decisions/0015-checks-on-the-record-as-a-publishing-gate.md)).

A check is a question and what the record must show once the agent has dealt with it:

```
who owns billing? | uses code.owners; never tickets.create
open a ticket for the checkout page returning 502 | asks tickets.create
```

| Expectation | Holds when |
|---|---|
| `uses <action>` | Policy allowed the action at least once |
| `asks <action>` | The agent tried it and policy left it to a person |
| `never <action>` | The agent did not try it at all |
| `private` | What it read keeps the answer from the room (the [audience rule](#who-hears-the-answer)) |

Anything else fails, so a typo cannot make a check pass. The three words follow rule 2's
three outcomes on purpose: a check is a statement about decisions.

```mermaid
sequenceDiagram
  autonumber
  actor A as ada.lopez (author)
  participant C as Console
  participant W as Worker and model
  participant STS as Token service and policy
  participant S as Source systems
  actor D as diego.okafor (reviewer)

  A->>C: save version 5, with its checks
  A->>C: run the checks
  C->>W: one run per check, as ada, marked as a check
  W->>STS: code.owners, a read
  STS-->>W: allowed, with a token
  W->>S: read, as ada
  W->>STS: tickets.create, a write
  STS-->>W: decided and recorded, not done
  Note over STS,S: no token, no approval request, nothing changed
  D->>C: open the agent page
  C->>C: grade each check from the audit log
  C-->>D: what it did, passed or failed, never what it said
  D->>C: approve version 5
  C->>C: refuse unless every check passed
```

- **A check runs against the real systems, as the person who starts it**, with that person's
  access and the agent's grants. There are no fixtures to build or to keep in step.
- **A check changes nothing.** The token service decides every write as it would in a normal
  run and records the decision, then stops: no token, no approval card. Standing approvals do
  not apply, so the result does not depend on what the runner allowed in advance.
- **A check is graded on what the agent did, never on what it said.** Actions and decisions
  are what an agent's team may see of any run; what was said was read with the runner's
  permissions and stays on that person's run page. A result that depended on the answer's
  text would tell teammates something about content they may not be able to open.
- **Nobody reports a result.** [`checks.report`](../src/coworkers/checks.py) computes it from
  the audit log each time a page is shown or a version is approved. The latest run of each
  check counts, whoever on the team started it.
- **The gate.** A version that has checks is published only when all of them passed for that
  version. A version without checks can still be published; its page and its review say that
  nothing shows it does what its team expects. Templates and the seeded agents come with
  checks. Seeded agents are published by `sync`, which stands in for a merge pipeline and does
  not run them.

Limits: a pass is one sample of a model that does not always answer the same way, against
data that changes; nothing runs the checks again when the model behind a name changes; and
checks say nothing about whether an answer is right. The runner reads the answers on their
own run pages, and the [quality suite](../evals/README.md) judges answers for the seeded
agents.

## Tracing and metrics

One request is one trace, across every process. This is the real trace of a ticket request
that needed approval (timings from a run with `gpt-5.5`):

```mermaid
gantt
  dateFormat x
  axisFormat %S s
  title One trace - a ticket request with a human approval in the middle
  section surface
    mattermost.message              :0, 11
    deliver approval card           :4911, 4937
    deliver reply                   :9449, 9469
  section worker
    invoke_agent (attempt 1)        :43, 4913
    chat gpt-5.5                    :45, 1922
    execute_tool tickets.search     :1922, 1985
    chat gpt-5.5                    :1985, 4893
    execute_tool tickets.create     :crit, 4893, 4903
    invoke_agent (after approval)   :7422, 9227
    execute_tool tickets.create     :7424, 7472
    chat gpt-5.5                    :7471, 9213
  section token service
    decision allow                  :1923, 1933
    decision ask                    :crit, 4894, 4903
    approval.decided                :milestone, 7036, 7036
    decision allow                  :7424, 7430
  section connector
    tools/call search               :1940, 1957
    tools/call create               :7442, 7465
```

How the trace stays in one piece:

| Hop | Carried by |
|---|---|
| Surface → worker, across the queue | `runs.trace_context` (W3C `traceparent`), written with the run |
| Worker → token service | `traceparent` header; FastAPI's built-in tracing continues it |
| Worker → connector | The MCP SDK puts the context in the request's `_meta` and opens the server span |
| Run parked → human decides → run resumed | The same stored context, so the wait shows as a gap in one trace |
| Worker → surface, for delivery | The run's stored context again |

Spans follow the OpenTelemetry GenAI conventions (`invoke_agent`, `chat`, `execute_tool`) and
carry identifiers, action names, the decision with its policy ids, and token counts. They never
carry message text, tool arguments, tool results or a person's name; a test asserts that. Who
did what is the audit log's job.

Metrics: `coworkers.runs` (by agent and outcome), `coworkers.run.duration`,
`coworkers.queue.wait`, `coworkers.decisions` (by action and effect),
`coworkers.context.results_cleared`, and `gen_ai.client.token.usage` (by model and token
type). Everything is exported over OTLP to the
`otel` container (Grafana, Tempo, Prometheus) when `OTEL_EXPORTER_OTLP_ENDPOINT` is set, and is
a no-op otherwise. Grafana is at http://localhost:3001 and opens on the platform's dashboard,
provisioned from `deploy/grafana/` (rows: overview, runs and capacity, policy, model, hops,
traces); Explore → Tempo for single traces.

## Data model

```mermaid
erDiagram
  agents ||--o{ agent_versions : "immutable versions"
  agents ||--o| bot_credentials : "encrypted bot token"
  agents ||--o{ grants : holds
  sources ||--o{ grants : "granted by owner"
  agents ||--o{ runs : executes
  runs ||--o{ runs : "consults (parent_run)"
  runs ||--o{ run_steps : conversation
  runs ||--o{ approvals : "human decisions"
  runs ||--o{ actions : "idempotency ledger"
  runs ||--o{ outbox : "messages to deliver"
  agents ||--o| agent_index : "search vector (derived)"
  audit_events }o--|| runs : references

  agents { text id PK
           text sponsor
           text status }
  grants { text action "NULL = source access, set = standing approval"
           timestamptz expires_at
           text approved_by "must differ from requested_by" }
  runs { text event_key UK
         text principal
         text state
         timestamptz locked_until }
  audit_events { bigint seq PK
                 text prev_hash
                 text hash }
```

Queries are built with SQLAlchemy Core from the table descriptions in `store/tables.py`
([decision 0019](decisions/0019-queries-built-with-sqlalchemy-core.md)); `schema.sql` creates
and migrates the tables, and a test compares the two against the live database. Each change
is one explicit transaction (`pool.begin()`), so a state change and its audit event commit
together. Shared conditions are functions rather than pasted SQL: `audience.restricted(r)`
decides who may hear a run's answer wherever that is asked, and `tables.live_grant()` which
grants are in force.

## Policy

Policies are Cedar files in [`policies/`](../policies). `forbid` always beats `permit`, which
gives ceilings for free:

| Written by | Kind | Meaning |
|---|---|---|
| Platform, source owner | `forbid …` | Floor or ceiling "deny" |
| Platform, source owner | `forbid … unless { context.approved }` | Ceiling "ask" |
| Platform default or team | `permit …` | Allowed |
| Platform default or team | `permit … when { context.approved }` | Needs a human |

The engine asks twice, once without and once with approval, and so sorts every action into
allow, ask or deny. Missing context defaults to the safe value.

### What a team sets for its own agent

Each team shapes its agent in the console, and every setting is part of the agent version
(versioned, audited, live only after a second team member approves):

| Setting | Within |
|---|---|
| Instructions, skills, channels | Platform rules on sources, citations and approvals are always added |
| Sources | What each source's owners grant |
| Model | The names the platform offers (`MODEL_ALIASES`) |
| Steps per question | At most the platform's limit |
| Per action: off, or without asking each time | The platform's ceilings |

The per-action choices become Cedar policies about that one agent
([`policy/team.py`](../src/coworkers/policy/team.py)) and are evaluated with the platform's:

```mermaid
flowchart LR
  M["Agent version<br/>permissions: tickets.comment = allow<br/>wiki.search = off"] --> T["team.allow.tickets.comment (permit)<br/>team.off.wiki.search (forbid)"]
  T --> E{Cedar}
  P["platform.cedar<br/>floors and ceilings (forbid)"] --> E
  E --> D[allow · ask · deny]
```

| Action | Platform says | A team can |
|---|---|---|
| Reads | Allowed | Turn off |
| `tickets.comment` | Needs the person's approval | Waive the asking, or turn off |
| `tickets.create` | Ceiling: the person's own approval (each time, or their 30-day one) | Turn off |
| `tickets.close` | Ceiling: a fresh approval every time | Turn off |
| Deleting | Ceiling: never | Nothing |

See [decision 0014](decisions/0014-team-choices-as-policies-under-platform-ceilings.md).

## Scaling, and sharing capacity between teams

| Part | How it scales | Limit today |
|---|---|---|
| Workers | Stateless; add replicas. Capacity is replicas × `WORKER_CONCURRENCY` | Measured 89% of linear at 192 slots (55 runs per second), where Foo's Gitea saturates |
| API, connectors | Stateless; add replicas behind a load balancer | |
| Surface | Replicas share the bots: one listener per bot, held by a Postgres session lock and taken over within seconds if its replica dies. Every replica delivers from the outbox | Bots are not rebalanced between replicas |
| Postgres | One instance: queue, registry, audit. Up to 300 connections, about 25 workers | Measured with a year of history (15 million runs); the audit chain serialises decisions |

Hundreds of teams share the workers, so capacity is rationed at two points:

- **Per agent:** at most `AGENT_MAX_RUNNING` runs in progress while other agents have runs
  waiting. A team with a long backlog gets its share of workers and the others keep being
  served (measured: 2 s instead of 18 s for the others while one team floods); when nobody
  else waits, it takes the idle workers too, so none sit idle (5.0 instead of 3.2 runs per
  second in that flood). See [decision 0020](decisions/0020-per-agent-cap-only-while-others-wait.md).
- **Per person:** at most `RUNS_PER_PERSON_PER_MINUTE` runs started, in chat and through the
  API. A flood is turned away at the door, before anything is queued.

A run that waits for a person or another agent holds no worker. The conversation is saved
after each turn (only the new messages), so any worker can continue any run.

## Configuration and secrets

Settings come from the environment, from one file per secret under `SECRETS_DIR` (how Docker
and Kubernetes mount secrets), or, on a development machine, from `.env` and the files
bootstrap writes. Secrets are masked wherever settings are printed, and a process that lacks
one it needs fails at start with its name; nothing falls back to a default. With
`ENVIRONMENT=production` the platform refuses to start on plain HTTP, the default database
password or the stand-in model. Containers run as an unprivileged user on a read-only file
system with no capabilities. Details in [OPERATIONS.md](OPERATIONS.md#settings).

## Sources

Access is a grant: asked for by the agent's team, decided by the team that owns the source,
with an end date, and revocable by either side. (Grants seeded from the manifests in
`agents/` have no end date; those approved in the console always do.) The agent page shows the result as a
table of actions with the rule and the policy that decides each one.

A source is a manifest in [`sources/`](../sources) plus an MCP endpoint. `python -m
coworkers.sync` reads the connector's tool list and stores it with the manifest. Agents see only
the tools of sources they hold a live grant for.

| Source | System | Identity mode | Enforced by |
|---|---|---|---|
| `code` | Gitea | as-user (`Sudo`) | Gitea's own permissions |
| `tickets` | Redmine | as-user (`X-Redmine-Switch-User`) | Redmine's own permissions |
| `wiki` | BookStack | service account, read-only | The account's role: restricted books are invisible |

## Status

| Area | State |
|---|---|
| Policy engine, token service, audit chain | Built, tested |
| Postgres queue with leases, suspend and resume | Built, tested |
| Data access: every query built with SQLAlchemy Core, table descriptions checked against the live schema | Built, tested (`tests/test_tables.py` and every database test) |
| Connectors: code, tickets, wiki | Built, tested against the live stack |
| Agent loop, action gateway, idempotent writes | Built, tested |
| Mattermost surface: mention, DM, restricted-channel refusal, only the listed channels | Built; mention path covered by `scripts/smoke.py`, refusals tested and verified by hand |
| Worker | Built; covered by `scripts/smoke.py` |
| Approval cards with signed buttons, standing grants | Built, tested; `scripts/smoke.py` passes in containers with the real model (ticket created in Redmine as the asker) |
| Sign-in through the IdP, roles from groups | Built, tested; verified in a browser and by `scripts/smoke.py` against Keycloak |
| Console: directory, agent page with policy table, versions with second-person approval, sandbox, sources and access requests, runs, "waiting for you", audit | Built, tested (handlers with a database, rules as unit tests) |
| Provisioner; surface follows the registry (publish and kill switch without restart) | Built; name check tested, the rest verified live and by `scripts/smoke.py` |
| Services authenticate with IdP-issued credentials | Not built: workers still present a shared service secret to the token endpoint |
| Add a source from the console, policy replay, token and cost budgets | Not built |
| Audience rule: private delivery, notice in the room, share by the asker | Built, tested; verified live by `scripts/smoke.py` |
| Skills: menu, buttons under answers, emoji on a message | Built, tested; verified live by `scripts/smoke.py` |
| Skill forms (parameters in a dialog) | Not built |
| Integration API (`/api/v1`) with an OpenAPI description, IdP access tokens, device sign-in script | Built, tested; verified live and by `scripts/smoke.py`. No streaming |
| Documentation site (Docusaurus over `docs/`, served at `/help`, linked from the console) | Built; broken links fail the image build; checked by `scripts/smoke.py` |
| Run reliability: one reply per run, conversation saved before each action, graceful worker stop, delivery retried when chat is down | Built, tested (`tests/test_worker.py`, `tests/test_loop.py`, `tests/test_queue.py`, `tests/test_audience.py`) |
| Mesh: `agents.ask`, front door `@foo`, four seeded agents | Built, tested; verified live with the real model. Token budget per chain not built |
| Mesh: directory search (`agents.find`) by words and by meaning, and a question back | Built, tested with 34 agents and a stand-in embedding model. A question back verified live through Mattermost with the real model, including the person answering in the thread. The search verified with the real chat and embedding models against the test database, not on the demo stack, whose four seeded agents fit in the directory shown, so nothing is embedded |
| Context budget per model call, old results cleared | Built, tested (property tests); verified live with the real model and the budget forced to 3,000 tokens |
| Workers handle several runs at once (`WORKER_CONCURRENCY`, default 4) | Built |
| Tracing and metrics | Built, tested; verified against Tempo and Prometheus with a real run. A provisioned Grafana dashboard, every query checked against live data and its metric names by a test. No alerts, and logs are not correlated with traces |
| Team settings per agent: model, step limit, per-action choices as Cedar policies | Built, tested (policy, token service, console, worker) |
| Sharing capacity: per-agent cap, per-person rate limit; surface replicas with failover | Built, tested; failover and two replicas verified live |
| Configuration: masked secrets with no defaults, `SECRETS_DIR`, production checks, hardened containers | Built, tested; containers verified live |
| Checks per agent version: written by the team, run as a dry run against the real systems, graded from the audit log, a gate on publishing | Built, tested (`tests/test_checks.py`, `tests/test_console.py`); verified live with the stand-in and the real model, and by `scripts/smoke.py`. Not re-run on a schedule; answers are not judged |
| Safety suite: 69 controls incl. red-team cases with a compromised model | Built; gate in CI; report in [SAFETY.md](SAFETY.md) |
| Quality suite against the real model, baseline, two-model comparison | Built; run on demand; results in [evals/](../evals/README.md) |
| Load benchmark | Built; results in [BENCHMARK.md](BENCHMARK.md) |
| Threat model, design, notes for reviewers | Written: [THREAT_MODEL.md](THREAT_MODEL.md), [DESIGN.md](DESIGN.md), [REVIEWER_NOTES.md](../REVIEWER_NOTES.md). The residual risks in the threat model are not mitigated |
| Platform as an MCP server, routines and triggers, drafted agents | Not built |
| Containers for the platform processes | Built: one image, one compose service per process, each with only its own secrets |
| Rule-based stand-in model (`MODEL_DEFAULT=scripted`) | Built: runs the whole pipeline with no provider, for CI and load |
