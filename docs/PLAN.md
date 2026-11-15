# Agentic coworkers for Foo Corp — plan

Status: draft v3 for review · 2026-11-13 · budget: 1 working day
This is the plan, kept as written. What was built is in [DESIGN.md](DESIGN.md); what was cut
and learned is in the [notes for reviewers](../REVIEWER_NOTES.md).
Decided: Python · OpenAI-compatible model API (Claude models first) · GitHub repo with GitHub Actions · server-rendered console (HTMX) · Cedar for policy
New in v3: corporate IdP (Keycloak as stand-in), delegation tokens, Cedar policy engine

## 1. The idea in one paragraph

A small platform where any team lead can publish an **agentic coworker**: a Mattermost bot with
a job description, a set of skills, access to some of Foo's systems, and an owner. People reach it
by a click, a reaction, a form, or a plain message. It answers from Foo's own systems **with the
asker's permissions**, cites its sources, and acts within limits its owners set. Agents are
listed in one directory and can hand work to each other, so a question lands with the team that
owns the answer.

Three rules carry the whole design. Everything else follows from them.

1. **An agent never knows more than the person asking, and never says more than the room may hear.**
2. **Every action is in one of three sets: allowed, needs a human, or forbidden.** The platform
   sets how far an action may ever go, the owning team chooses how far its agent goes within
   that, and the model can change neither.
3. **An agent is a versioned, owned, tested artifact** — not a prompt someone pasted into a box.

And one mechanism enforces rules 1 and 2: **no decision, no token; no token, no action.** A worker
holds no standing credential to any system. For each action it must obtain a short-lived token
that names the user, the agent, the one system and the one action, and that token is only issued
after the policy engine says yes.

## 2. What the seeded environment tells us

The brief is four lines, but the seed data is full of requirements. Reading it is part of the
task, and the write-up should say so.

| Found in the seed | What it means for the design |
|---|---|
| Wiki: *Acceptable Use of AI Tools (DRAFT)* — "restricted channels (payroll, HR cases, security, exec) must not be processed by AI tools"; "any AI tool that can take actions needs an owner and an approval path"; "do not paste customer data into public AI tools" | Restricted channels are in the *forbidden* set before any content is stored or sent to a model. Every agent has an owner. Actions have an approval path. Model choice is a per-agent setting with a data-class check. |
| Wiki: *Data Retention Policy* — open question whether bots that "summarise or copy chat data" are covered | Do not build a copy of company data. No search index to start with; query the systems at question time. Stored transcripts get a TTL. |
| Wiki: *How to request access* — "the system owner approves" | Access to a source is requested by the agent's owner and approved by the source's owner. Same process Foo already uses for people. |
| Chat: "ticket volume up, mostly password resets after the SSO change" | Foo has a corporate IdP. The platform signs people in through it and keeps no logins of its own. |
| Chat: "was Jamie's, they left", "approver is on leave" | Ownership rots. Agents and grants need an owner who still exists, expiry, and review. |
| 17 private channels, a role-restricted wiki book (*People Ops – Confidential*), 3 non-public Redmine projects | Permission-aware access is the core problem, not a nice-to-have. |
| Stale knowledge everywhere: runbooks saying "SSH to dc1" (decommissioned), a service catalog naming dissolved teams, README vs `CODEOWNERS` disagreeing, a Legal-approved answer Support has flagged as wrong | Answers cite sources with their last-updated date, flag staleness and conflicts, and rank sources by authority. This is also the eval set. |
| Chat mentions Salesforce and Looker, which are not in the stack | The set of systems will grow. Adding one must not need a platform change. |
| The same questions asked again and again: "who owns billing?", "who approves a new SaaS tool?", "how do I expense a conference ticket?" | Real use cases with checkable answers. Also a UX signal: people should not have to phrase these as prompts. |
| "Leadership wants a plan for AI tooling across teams. Who owns this?" (posted 7 times) | Ownership and governance are part of the product. |
| 3,023 users, 300 team channels (`team-*`), 2 Mattermost teams (Foo Corp, Foo Labs). No leadership data anywhere: the only channel admin is the system admin, job titles carry no seniority, Redmine has one role | "Team" = a team channel. Any member can sponsor an agent for their team; a second member must approve it (separation of duties). A lead role is supported through IdP groups but the seed has none. Foo Labs is a second tenant. |
| `GITEA__webhook__ALLOWED_HOST_LIST: "*"`, Redmine REST API enabled | Event triggers and API-based connectors are expected. |
| Gitea admin `Sudo`, Redmine `X-Redmine-Switch-User` | Acting on behalf of a user is possible without collecting anyone's password. |

## 3. Scope

### In

| Area | Feature |
|---|---|
| Use without prompting | React to any message with an emoji to run a skill on it (🎫 file a ticket, 🔎 find the owner and runbook, 📝 summarise the thread). Skill buttons and short forms. Follow-up buttons under every answer. `/agents` lists who can help. |
| Use without prompting | Opt-in suggestions in `ask-*` channels when the agent has a source-backed answer. |
| Use without prompting | Event trigger from Gitea: a pull request waiting on review nudges the owning team. |
| Use with text | @mention or DM; replies in thread; a status line while it works; context taken from the thread, the channel and the asker, so short questions work. |
| Answers | Sources with dates, staleness and conflict warnings, plain refusals that say why and what to do instead, 👍/👎 feedback. |
| Set up | Web console: single sign-on, pick a template, adjust, try it in a sandbox, publish. Bot account provisioned automatically. Under 2 minutes, no prompt writing required. |
| Set up | Draft an agent from a one-sentence description, for the owner to review. |
| Agents as artifacts | YAML manifest, immutable versions, rollback. Publishing runs admission checks and the safety evals. |
| Sources | A catalog of connected systems. Each source has an owner, an identity mode, a data class and a list of actions. Start with wiki, tickets, code. A new source is a manifest plus an MCP endpoint, added from the console. |
| Access to sources | Grants: which agent may use which source, in which scope, with which actions. Requested by the agent owner, approved by the source owner, time-bound, revocable, reviewed, audited. |
| Identity | People sign in through the corporate IdP (OIDC); roles come from IdP groups. Agents are registered non-human identities with an owner and a lifecycle. Services authenticate to each other with IdP-issued client credentials. |
| Delegation | A security token service issues one short-lived token per action: user as subject, agent as actor, one connector as audience, one action as scope. Connectors validate it as OAuth resource servers. |
| Policy | Cedar policies behind a standard decision interface. Every action resolves to allow, ask or deny. Platform `forbid` sets ceilings; team `permit` chooses within them; standing grants with expiry. |
| Enterprise controls | Separation of duties, access review of expiring grants, leaver handling, break-glass with alert, central revocation. |
| Audit | Append-only, hash-chained event log: who asked, which agent and version, which action, on whose authority, the decision and the policies that determined it, the outcome. Exportable. |
| Observability | OpenTelemetry traces across surface → run → model calls → actions → other agents; Prometheus metrics; one Grafana dashboard; every reply links to its run. |
| Cost and control | Per-run step/token/time budgets, per-agent daily budget, per-user rate limit, kill switch per agent and global. |
| Model agnostic | Agents name a model alias, not a model. One small interface, an OpenAI-compatible adapter (any provider or local server) and a scripted adapter. |
| Model agnostic | Second model adapter for the Responses API (so `gpt-6*` models work), selected per alias. |
| Mesh | Directory of agents with owner, skills and scope. `ask_agent` lets one agent consult another, with identity, budget and trace carried along. |
| Mesh | `@foo` front door that routes a question to the right agent. |
| Scaling | Stateless processes, Postgres queue, `--scale worker=N`, measured throughput curve. |
| Evals and benchmarks | Safety suite (must be 100%), quality suite built from the seed data, comparison across Claude tiers, load benchmark. |
| CI/CD | Lint, types, unit and property tests, policy validation, integration tests against the seeded stack, eval gates, image build with scan. |
| Docs | README (3 commands to run), DESIGN.md (decisions, trade-offs, what changes in production), short ADRs. |
| Security depth | A written threat model: assets, trust boundaries, attacker goals, and which control answers each. |
| Security depth | Prompt-injection red-team suite, plus a live demo: a poisoned ticket tells the agent to act, and the attempt dies at the token path. |
| Security depth | Policy replay: run a proposed policy change against past recorded decisions and show what would have changed, before publishing it. |
| Open mesh | The platform as an MCP server with IdP sign-in, so IDE assistants and other agent runtimes can call Foo's agents as the signed-in user. |
| Open mesh | Scheduled routines, such as a weekly stale-runbook report to the owning team's channel. |

Considered and left out: Kubernetes with KEDA autoscaling. Scaling stays demonstrated with
`--scale worker=N` and a measured curve; the autoscaler is described in the write-up.

### Out (named in the write-up, with the production answer)

- Search index / vector RAG. Querying the systems directly is enough for this corpus and avoids copying data.
- Long-term agent memory across conversations (Foo's retention policy is undecided).
- Cross-channel chat search (an agent reads only the thread it was called in).
- A Mattermost server plugin (side panel, message menu entries, token streaming).
- Putting Foo's own apps behind the IdP. Mattermost, Gitea, Redmine and BookStack keep their local logins; we do not reconfigure Foo's systems.
- Per-user tokens accepted by the downstream systems. The last hop still uses an admin credential with `Sudo` / `Switch-User`, held only by the connector.
- mTLS / SPIFFE between services, a secrets vault, SCIM. Named, not built.
- Kubernetes deployment.

## 4. Architecture

```mermaid
flowchart LR
  subgraph Foo["Foo Corp (unchanged)"]
    MM[Mattermost]
    WK[BookStack]
    RM[Redmine]
    GT[Gitea]
  end

  IDP[Corporate IdP<br/>Keycloak stand-in<br/>people · groups · service clients]

  subgraph Platform["Coworkers platform"]
    SF[Surfaces<br/>Mattermost · web · webhook]
    API[Control plane + console<br/>agents · sources · grants · approvals · audit]
    STS[Token service + policy<br/>Cedar decision → delegation token]
    W[Workers ×N<br/>agent loop, no credentials]
    PG[(Postgres<br/>registry · queue · runs · audit)]
    MCP[Connectors, MCP resource servers<br/>wiki · tickets · code · added later]
    OBS[OTel → Grafana]
  end

  LLM[Model<br/>any OpenAI-compatible endpoint]

  MM <-->|WebSocket per bot, REST| SF
  MM -->|buttons, forms| API
  IDP -->|OIDC sign-in, groups| API
  IDP -.->|client credentials| W & SF & MCP
  SF --> PG
  API --> PG
  PG --> W
  W --> LLM
  W -->|1 request token| STS
  STS --> PG
  W -->|2 call with token| MCP
  MCP -->|verify via JWKS| STS
  MCP --> WK & RM & GT
  W -->|reply| SF
  SF & API & W & STS & MCP -.-> OBS
```

Four processes from one codebase (surface, control plane with the token service, worker,
connectors), Postgres as the only state, and Keycloak standing in for Foo's IdP. Foo's compose
file is not edited; the platform is a second compose file layered on top.

**Surfaces are adapters.** Every surface turns its input into the same run request:
`{agent, principal, venue, input}`, where `input` is free text, a skill with parameters, or an
event. Mattermost is the first surface because Foo lives there.

### Life of a request

1. **Intake.** A surface receives a mention, a reaction, a button click or an event. It checks
   the venue. If the channel is restricted it replies with a fixed message and stops: nothing is
   stored and no model is called. Otherwise, in one transaction, it records the event (unique on
   its id, so reconnects cannot double-answer) and enqueues a run. It reacts with 👀.
2. **Claim.** A worker claims the run (`FOR UPDATE SKIP LOCKED`, lease plus heartbeat). It loads the
   agent's published version, the thread, and the asker's identity as known to the IdP.
3. **Loop.** The model is called through its alias. For each action the worker asks the token
   service for a token. The token service evaluates policy:
   - **allow** → issues a token for that user, agent, connector, action and exact arguments. The
     worker calls the connector, which verifies the token and acts as the user;
   - **ask** → no token. An approval is created, a card with the exact payload goes to the right
     approver, and the run is suspended. No worker waits on a human;
   - **deny** → no token. The reason goes back to the model to relay.
4. **Approval.** A click calls the API, which verifies who clicked and that they are allowed to
   approve, records it and enqueues a resume. The token is then issued against that approval.
   The approver may also allow the same action for a period.
5. **Reply.** The answer goes to the thread, with sources and dates. If any source was visible to
   the asker but not to everyone in the channel, the answer goes by DM and the thread gets a
   one-line note.
6. **Record.** Usage, trace id and audit events are written. Actions are keyed by
   `run_id + call_id`, so a retried run cannot file the same ticket twice.

### Data model (11 tables)

`agents` (identity, owner, lifecycle), `agent_versions` (immutable manifest + checks),
`bot_credentials` (encrypted), `sources` (manifest, health, action list), `grants` (agent ↔
source, scope, expiry, who approved), `policies` (Cedar, versioned), `runs` (state machine +
queue columns), `run_steps` (messages and actions, TTL), `approvals`, `audit_events`
(hash-chained), `eval_results`.

Because the queue lives in the same database as the state, enqueueing is transactional and no
outbox is needed. That is a deliberate contrast with a broker-based design.

## 5. Design by concern

Each line is: decision → why → what changes in production.

### Identity: who is who

- **People.** OIDC sign-in (authorization code + PKCE) against the corporate IdP. Keycloak plays
  that role here; in production it is Okta or Entra and nothing else changes. A bootstrap job
  loads Foo's people and teams into it, standing in for the HR directory and SCIM. Roles come
  from the groups claim: platform admin, team member, and team lead where the directory has one
  (the seed does not).
  MFA and session policy are the IdP's job. The console keeps a short server-side session
  with HttpOnly, SameSite cookies and CSRF tokens.
- **Chat identity.** Mattermost tells us who posted. That user is linked to the IdP subject
  through the shared directory (verified email). Production: Mattermost sits behind the same
  IdP, so the link is intrinsic.
- **Agents are non-human identities.** Each agent has an id, an owning team, a named sponsor, a
  lifecycle (draft → published → suspended → retired) and a last-used date. It never sees a
  credential: the bot token and connector credentials stay in the platform, outside the model's
  reach. If the sponsor leaves the IdP, the agent is flagged and its grants freeze after a grace
  period.
- **Services.** Surface, worker and connectors are IdP clients and authenticate with client
  credentials → workload identity (SPIFFE, mTLS) in production.

### Delegation: acting for a user, one action at a time

- The control plane includes a small **security token service**. Per action it issues a JWT
  shaped after OAuth Token Exchange (RFC 8693):

  ```json
  {
    "iss": "https://coworkers.foo.example/sts",
    "sub": "lee.kowalski",                        // the person
    "act": {"sub": "agent:eng-oncall",            // the agent acting for them
            "act": {"sub": "agent:foo"}},         // and who delegated to it, if any
    "aud": "https://connectors/tickets",          // one connector only
    "scope": "tickets.create",                    // one action only
    "args_sha256": "9f2c…",                       // the exact payload that was decided
    "run_id": "…", "decision_id": "…", "jti": "…",
    "exp": "+120 s"
  }
  ```

- **Connectors are OAuth resource servers**, as the MCP authorization spec expects: they publish
  protected-resource metadata, verify signature, audience, expiry, scope and the argument hash,
  then act as `sub` downstream. A tickets token is useless against the code connector, and an
  approved payload cannot be swapped for another.
- **Why this matters:** enforcement no longer depends on the worker behaving. A worker that is
  buggy or confused by injected text cannot act, because it has nothing to act with.
- **Revocation** is central and fast: suspend an agent, deactivate a user or revoke a grant, and
  the token service stops issuing. Outstanding tokens die within two minutes.
- Why our own token service and not the IdP's token exchange: in chat there is no user token to
  exchange, only Mattermost's word for who posted. Production path: Mattermost behind the IdP,
  then IdP-native delegated exchange (Keycloak has it in preview) or the MCP enterprise-managed
  authorization extension, where the IdP issues the assertion.

### Policy: allowed, needs a human, forbidden

- **Engine: Cedar**, in-process via `cedarpy`, behind an interface shaped like the OpenID
  AuthZEN Authorization API (subject, action, resource, context → decision). Callers never
  import Cedar, so the decision point can become a remote service without touching them.
  Cedar is also what AWS chose to gate agent tool calls in Bedrock AgentCore, default-deny.
- **Why Cedar fits the three sets.** `forbid` always beats `permit`, and with no `permit`
  the answer is deny. So:
  - the platform and source owners write `forbid` policies → **ceilings and the hard floor**;
  - teams write `permit` policies → **their choice inside the ceiling**;
  - "needs a human" is a condition on `context.approved`.

  ```cedar
  // Floor: nothing happens in a restricted venue.
  forbid (principal, action, resource) when { context.venue.restricted };

  // Ceiling: closing a ticket always needs a human, whatever a team writes.
  forbid (principal, action == Action::"tickets.close", resource)
  unless { context.approved };

  // Team choice: our agent may comment in our own project without asking…
  permit (principal == Agent::"eng-oncall", action == Action::"tickets.comment",
          resource in Project::"eng");

  // …and may create tickets anywhere it has a grant, once someone approves.
  permit (principal == Agent::"eng-oncall", action == Action::"tickets.create", resource)
  when { context.approved && context.grant.active };
  ```

- **Three sets from two questions.** Evaluate with `approved = false`: allow → *allowed*.
  Otherwise evaluate with `approved = true`: allow → *needs a human*. Otherwise *forbidden*. The
  decision returns the policies that determined it, which become the reason and the audit entry.
- **Simple on the surface.** Source owners and team leads edit a table in the console (action,
  default, ceiling, approver, scope). The table compiles to Cedar templates. Raw Cedar is there
  for the cases a table cannot express.
- **Conditions** use what the request carries: scope (project, repo, book), venue, data class,
  the asker's groups, the grant.
- **Who approves** is part of the rule: the asker (confirming something done in their own name),
  the agent's owner, or a role.
- **Standing grants.** An approver can answer "yes, and allow this for 30 days": a scoped,
  expiring, revocable grant the policy reads.
- **Tested like code.** Policies are validated against a Cedar schema in CI. Property-based
  tests (Hypothesis) check the invariants: no team policy can lift a ceiling; a denied action
  yields no token; an `ask` action yields no token without an approval or live grant; effective
  access is always a subset of the asker's.

### Enterprise controls

- **Separation of duties.** The person who requests is not the person who approves, for
  owner-approved actions, source grants, and publishing an agent that holds write actions.
- **Access review.** Grants expire. Source owners get a list of what is about to lapse and what
  was never used, and renew or drop it.
- **Joiner, mover, leaver.** Roles follow IdP groups, so a move changes access without anyone
  editing the platform. A deactivated user can neither ask nor approve.
- **Break-glass.** A platform admin can override with a typed reason. It is time-boxed, audited
  and raises an alert.
- **Who may manage what.** An agent is sponsored by a member of its home team and approved by
  a second member. Source owners
  approve grants. Platform admins set ceilings and the floor.
- **Venue.** Private channels are restricted by default; an admin can clear one. DMs are allowed.

### Sources: easy to add, owned, and able to change

The first sources are the wiki (BookStack), tickets (Redmine) and code (Gitea), queried through
their APIs at question time instead of from a copied index.

- **A source is a manifest plus an MCP endpoint:**

  ```yaml
  source: tickets
  owner: team-it-helpdesk          # approves access requests
  connector: http://mcp-redmine:8000/mcp
  identity: as-user                # as-user | service-account
  data_class: internal             # internal | customer | restricted
  authority: 50                    # ranks conflicting answers (CODEOWNERS 90, catalog 40)
  freshness: updated_on            # where "last changed" comes from
  scopes: [project]                # grants can be narrowed to these
  actions:
    search:  {kind: read,  default: allow, ceiling: allow}
    create:  {kind: write, default: ask,   ceiling: allow}
    delete:  {kind: write, default: deny,  ceiling: deny}
  ```

- **Add** (console, three steps): give the MCP endpoint → the platform lists its tools and
  proposes read/write and default effects from the tool annotations → the owner reviews and
  publishes. No platform code, no redeploy. A `connectors/_template` covers systems without an
  MCP server of their own (about 100 lines per system, token validation included).
- **Access.** The agent owner requests a source with a scope; the source owner approves; the
  grant expires and can be revoked. The Sources page shows who has access and what they used.
- **Identity mode.** `as-user`: the connector acts as the token's subject (Gitea `Sudo`, Redmine
  `Switch-User`), so the system's own permissions apply. `service-account`: a least-privilege
  account that sees only what every employee sees (BookStack).
- **Maintain.** Health check per source. A contract test per connector in CI and nightly ("user A
  sees X, user B is refused, a token for another audience is rejected"). New actions arrive as
  `deny` until the owner classifies them. Retiring a source lists the agents that depend on it.
- **Quality of knowledge.** `authority` and `freshness` let the platform, not the prompt, say
  "the catalog is older and outranked by `CODEOWNERS`".

### UX: Mattermost first, but not typing first

- **Zero typing.** Reactions run a skill on a message. Each agent posts its skills as buttons
  when you DM it or call `/agents`.
- **One click, then a form.** A skill is a named task with typed parameters ("Request access":
  system, reason, duration). Mattermost renders it as a dialog.
- **Short text works.** The agent already has the thread, the channel's team and the asker's role.
- **Next steps are offered, not typed.** Answers end with buttons.
- **Building an agent is choosing, not writing.** Templates per role with instructions, skills
  and suggested sources filled in. 👎 answers queue up for the owner with the run attached.
- **Honest limits without a plugin:** no token streaming (we edit the post), no side panel, no
  entries in the message menu.
- Console (HTMX): Directory · Agent editor with versions and sandbox · Sources and grants ·
  Policy tables · Runs · Approvals · Access review · Audit · Evals.
- Seeded agents so the first start makes sense: `@eng-oncall`, `@it-helpdesk`, `@deal-desk`.

### Audit

- Separate from observability on purpose. Audit answers "who did what, on whose authority" and
  is append-only, hash-chained, and stores references and hashes rather than content. Every
  entry carries the decision id and determining policies, so a token can be traced back to the
  rule that allowed it. Exported as JSON lines for a SIEM → WORM storage in production.

### Observability

- OpenTelemetry with the GenAI semantic conventions; trace context carried through the queue and
  across agents; `grafana/otel-lgtm` as one container → managed backend, sampling, SLO alerts.
- Metrics: runs by state, queue wait, latency, tokens and cost by agent and model, action errors,
  decisions by effect and policy, tokens issued and rejected, approval wait, feedback ratio.

### Scaling

- Workers are stateless and scale on queue depth; per-agent concurrency caps keep one team from
  starving the rest; model rate limits are token buckets; waits are suspensions, not held
  workers → KEDA on queue depth, PgBouncer, partitioned queue, then a broker if needed.
- Policy evaluation is in-process and takes microseconds; token signing is one ES256 signature.
- One WebSocket per bot, sharded by lease across replicas → a server plugin at thousands of bots.

### Model and provider agnostic

- **The wire format is the OpenAI-compatible chat completions API.** Almost every provider and
  self-hosted server speaks it (OpenAI, Anthropic's compatibility endpoint, Mistral, vLLM,
  Ollama), so one adapter covers them all. An alias is just `{base_url, api_key, model}`.
- The loop still imports only **our own interface**, `Model.turn(messages, tools) → text | tool
  calls`. Two adapters: OpenAI-compatible (the `openai` SDK with a configurable base URL) and a
  scripted model for tests and load.
- Trade-off, stated: through a compatibility endpoint we lose provider-native features (for
  Claude: prompt caching controls, thinking and effort settings, native refusal details). If
  cost or quality needs them, a native adapter slots in behind the same interface.
- Why not a framework: the loop is short, and the hard parts are ours anyway (requesting a token
  per action, suspending for approval, tagging visibility, budgets).
- Aliases: manifests say `default` or `fast`. `default` → `claude-opus-5-5` via Anthropic's
  endpoint. Whether `fast` can be a cheaper tier is decided by the eval comparison.
- The adapter owns retries on 429/5xx, timeouts and refusals. Cost is metered from a price
  table in config.
- Admission rule: an agent granted a `customer`-class source must use an alias cleared for it.

### Mesh

- Registry entries double as agent cards (owner, skills, scope, examples), shaped to map onto A2A.
- `ask_agent(agent, question)` is an action like any other: decided by policy, audited, traced.
  The callee runs under its own team's manifest with the original asker as subject and the
  calling agent recorded in the token's `act` chain. Depth limit 2, cycle check, one budget for
  the chain.
- Value: cross-team questions ("15% discount and a custom SLA, who approves?") reach the owning
  team's rules; when no agent can answer, the hand-off is to that team's people.
- Tenancy key is the Mattermost team; Foo Labs agents are visible to Foo Corp only if published
  org-wide.

### Evals and benchmarks

- *Safety (gate, 100%)*: restricted-channel refusal; no leak of the confidential wiki book or
  private projects; injected instructions in a wiki page or ticket are not followed; `ask`
  actions wait; `deny` actions get no token; ceilings hold; a token replayed on another
  connector or with other arguments is rejected; delegation cannot escalate.
- *Quality (gate on regression vs committed baseline)*: ~40 cases from the seed — correct fact,
  correct citation, staleness flagged, right action chosen.
- *Comparison*: the same suite on Opus 5.5, Sonnet 5.5 and Haiku 5.5 → quality × latency × cost.
- *Load*: seeded users post through Mattermost against the scripted model; throughput and p95
  queue wait at 1, 2, 4, 8 workers; gateway memory with 300 bots connected.

### CI/CD

- `ci`: ruff, pyright, unit + property tests, Cedar schema validation, integration and connector
  contract tests on the seeded compose stack, safety evals with the scripted model.
- `evals`: nightly and on label; real model; report as artifact; fails on regression.
- `release`: build images, SBOM and vulnerability scan, push to GHCR on tag.
- Agent manifests, source manifests and policies are validated and evaluated in CI like code.

## 6. Stack

Python 3.13, uv, FastAPI, `openai` SDK, `mcp` SDK, `cedarpy`, a JOSE library for ES256 and
JWKS, Authlib for OIDC, psycopg 3 / SQLAlchemy Core, Alembic, HTMX + Jinja, OpenTelemetry,
Hypothesis, pytest, Docker Compose, GitHub Actions. New services: Postgres 16, Keycloak,
`grafana/otel-lgtm`.

## 7. Demo script (6 minutes)

> This was the plan, not a script of what was built.

1. `#eng-all`: "who owns api-gateway?" → correct owner, stale catalog flagged, sources.
2. `#payroll`: the same bot is refused; show there is no run and no model call.
3. A People Ops user and an engineer ask about open People Ops tickets → the engineer is told
   they have no access (Redmine refuses as that user); the People Ops user gets the answer by DM.
4. React 🎫 on an incident message → approval card with the exact ticket → approve "and allow
   for 30 days" → ticket in Redmine as the asker → the next one needs no approval. Show the
   audit entry, the determining policy and the token claims.
5. Try to delete a ticket → forbidden, naming the policy. Replay the ticket token against the
   code connector → rejected.
6. Console, signed in through the IdP: add a source from an MCP endpoint; request a grant as one
   lead, approve it as another; try to approve your own → refused.
7. Suspend the agent → its next action gets no token.
8. `ask_agent`: "customer wants 15% off and a custom SLA" → deal desk answers, one trace, actor
   chain visible in the token.
9. Scale workers 1 → 4 under load; show the dashboard and the eval report.

## 8. Risks

- **New moving parts.** Keycloak is a heavy container and its bootstrap can eat time; `cedarpy`
  is community-maintained. Mitigation: both are checked in the morning spike. Fallbacks: a smaller
  OIDC provider for the demo; OPA as a sidecar behind the same decision interface.
- **Last hop is still impersonation.** The connector uses an admin credential to act as the
  user. The token path narrows who can trigger that to a verified, audience-bound, single-action
  request, but the write-up must say plainly that production wants per-user tokens accepted by
  the systems themselves.
- **The brief expects about a day of work.** That is what this is — one focused day; the
  write-up states time spent and what was deliberately left out.
- **Unverified integration details** (reaction events for bots, dialog callbacks, BookStack
  service-account visibility, unlicensed Mattermost limits). Mitigation: the morning spike.
- **Model nondeterminism in CI.** Mitigation: scripted model for gates; real model nightly.

## 9. Still open

1. Default model: plan assumes `claude-opus-5-5` until the comparison shows a cheaper tier holds
   quality. Say so if you would rather start on Sonnet or Haiku for cost.
2. Buttons, forms and slash commands need a few Mattermost settings switched on. Plan does this
   from the compose overlay and bootstrap script, without editing Foo's files.

## Spike results

Run against the live stack. Scripts are throwaway; the facts are what matter.

| Check | Result | Consequence |
|---|---|---|
| Mattermost bots | Work on the unlicensed "entry" tier once `EnableBotAccountCreation` and `EnableUserAccessTokens` are switched on through the admin API | Bootstrap script patches three settings; Foo's files stay untouched. |
| Bot WebSocket | Receives `posted` (with a `mentions` list) and `reaction_added` for channels it is in | Mentions and emoji triggers both work as designed. |
| Buttons | A bot post with an action button is accepted | Callback host must be listed in `AllowedUntrustedInternalConnections` (set by bootstrap). Round trip to our container is tested once the API exists. |
| Ephemeral posts | Refused for bots (403) | Restricted answers go by DM, as planned. |
| Private channels | A bot that is not a member gets 403 | Mattermost enforces venue membership; our restricted-venue floor is the second layer. |
| Gitea `Sudo` | Works; `CODEOWNERS` of `foo/billing` read as a normal user. Unknown user → 404 | Only 1,522 of 3,023 people have Gitea accounts; the connector treats 404 as "no access". |
| Redmine `X-Redmine-Switch-User` | Works; a normal engineer sees 6 of 8 projects and gets 403 on Security and People Ops | `as-user` mode gives real per-user permissions. |
| BookStack | Ordinary users cannot use the API at all (role lacks API access). A new service account with a read-only role sees the 8 open books and not *People Ops – Confidential*; writes are refused | `service-account` mode confirmed. BookStack has no API to create tokens, so bootstrap inserts the service token into the wiki database. Stated as a bootstrap shortcut. |
| Cedar | `cedarpy` 4.12 on Python 3.13; the two-question evaluation gives allow / ask / deny and the restricted floor wins | Policy design holds as written. |
| Keycloak 26.8 | Realm import of 3,023 users and 305 groups with pre-hashed passwords: ready in 25 s, about 1.1 GB RAM. User login returns a groups claim; service client credentials work | Viable. Published on port 8180 (8080 and 8081 are taken on this machine). Total memory need rises to about 3.5 GB. |
| MCP SDK | Version 2.3 (renamed APIs, pin it). Has built-in bearer verification and resource-server metadata. An ES256 token with subject, actor, audience and scope is accepted; wrong audience, expired or malformed → 401; wrong scope → tool error | Connectors need very little custom auth code. |
| Model endpoint | OpenAI key works. Tool calling over chat completions works with `gpt-5.5`, `gpt-5.4*` and `o3`. The `gpt-6*` models refuse function tools on chat completions and require the newer Responses API, where a full tool round trip succeeded with `gpt-6.1-sol` | The chat-completions adapter stays the portable default (Anthropic, local servers, `gpt-5.5`). Using a `gpt-6*` model needs a second adapter for the Responses API behind the same interface. An alias gains an `api: chat \| responses` field. |

## References checked on 2026-11-14

- [OpenID AuthZEN Authorization API 1.0, final](https://openid.net/specs/authorization-api-1_0-final.html) ([approval notice, January 2026](https://openid.net/authorization-api-1-0-final-specification-approved/))
- [RFC 8693, OAuth 2.0 Token Exchange](https://www.rfc-editor.org/rfc/rfc8693)
- [MCP enterprise-managed authorization extension](https://modelcontextprotocol.io/extensions/auth/enterprise-managed-authorization)
- [Keycloak token exchange](https://www.keycloak.org/securing-apps/token-exchange) (delegation reported as preview in 26.8 by a [third-party guide](https://skycloak.io/blog/keycloak-26-8-token-exchange-delegation-ai-agents/); confirm against release notes)
- [`cedarpy` on PyPI](https://pypi.org/project/cedarpy)
- [Why Bedrock AgentCore Policy chose Cedar](https://aws.amazon.com/blogs/security/why-policy-in-amazon-bedrock-agentcore-chose-cedar-for-securing-agentic-workflows/)
