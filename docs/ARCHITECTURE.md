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

One mechanism enforces rules 1 and 2: **no decision, no token; no token, no action.**

## Processes and what each one holds

```mermaid
flowchart LR
  subgraph Foo["Foo Corp (unchanged)"]
    MM[Mattermost]
    RM[Redmine]
    GT[Gitea]
    WK[BookStack]
  end

  subgraph Platform["Coworkers platform"]
    SF["Surface<br/><i>holds: bot tokens</i>"]
    API["API + token service<br/><i>holds: signing key</i>"]
    W["Worker ×N<br/><i>holds: model key only</i>"]
    CT["tickets connector<br/><i>holds: Redmine admin key</i>"]
    CC["code connector<br/><i>holds: Gitea admin token</i>"]
    CW["wiki connector<br/><i>holds: read-only wiki token</i>"]
    PG[("Postgres<br/>registry · queue · outbox · audit")]
  end

  LLM["Model endpoint<br/>OpenAI-compatible"]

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
| Surface | Bot tokens (encrypted at rest), button-signing key | Call a model or any source system |
| Worker | Model API key, a service secret for the API | Post to chat, sign tokens, approve its own requests, reach a source without a token |
| API / token service | Token signing key, button-signing key | Reach chat or source systems |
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
  SF->>MM: reply in thread
```

In a restricted channel the flow stops at step 3: the surface posts a fixed refusal, writes an
audit event without content, and creates no run. No model is called.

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
and changes nothing. "Approve, and allow for 30 days" writes a standing grant; a policy ceiling
can still demand a fresh decision every time (`context.approved_now`).

## Run states

```mermaid
stateDiagram-v2
  [*] --> queued: surface accepts an event
  queued --> running: worker claims (lease)
  running --> running: heartbeat renews lease
  running --> queued: lease expires (worker died)
  running --> waiting_approval: an action needs a human
  waiting_approval --> queued: approval decided
  running --> done: answer written to outbox
  running --> failed: error, or 3 attempts used
  done --> [*]
  failed --> [*]
```

A run waiting for a human holds no worker. Its conversation is stored in `run_steps`, so any
worker can continue it. Writes are recorded in `actions` before they are sent, so a retried run
never repeats one; if a worker died mid-write, the outcome is reported as unknown.

## Data model

```mermaid
erDiagram
  agents ||--o{ agent_versions : "immutable versions"
  agents ||--o| bot_credentials : "encrypted bot token"
  agents ||--o{ grants : holds
  sources ||--o{ grants : "granted by owner"
  agents ||--o{ runs : executes
  runs ||--o{ run_steps : conversation
  runs ||--o{ approvals : "human decisions"
  runs ||--o{ actions : "idempotency ledger"
  runs ||--o{ outbox : "messages to deliver"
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

## Sources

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
| Connectors: code, tickets, wiki | Built, tested against the live stack |
| Agent loop, action gateway, idempotent writes | Built, tested |
| Mattermost surface: mention, DM, restricted-channel refusal | Built; mention path covered by `scripts/smoke.py`, refusal verified by hand |
| Worker | Built; covered by `scripts/smoke.py` |
| Approval cards with signed buttons, standing grants | Built, tested; `scripts/smoke.py` passes in containers with the real model (ticket created in Redmine as the asker) |
| Console, Keycloak sign-in | Not built: realm file is generated, Keycloak not yet started |
| Reactions, skill buttons and forms, audience rule (DM fallback) | Not built |
| Mesh (`ask_agent`, directory) | Not built |
| Tracing and dashboard, evals, load benchmark | Not built |
| Containers for the platform processes | Built: one image, one compose service per process, each with only its own secrets |
| Rule-based stand-in model (`MODEL_DEFAULT=scripted`) | Built: runs the whole pipeline with no provider, for CI and load |
