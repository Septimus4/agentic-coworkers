# Threat model

What could go wrong when hundreds of teams run agents that read and change company systems,
what the platform does about it, and what it does not do yet. The controls listed here are
tested: each ID refers to a row of the generated [safety report](SAFETY.md).

## What is being protected

| Asset | Why it matters |
|---|---|
| Data in the wiki, tickets and code | Each system has its own permissions. An agent must not become a way around them, neither when it reads nor when it answers |
| The ability to change those systems | A ticket created or closed in someone's name is that person's act |
| People's trust in what an agent says | Answers must show where they come from and how old that is |
| Restricted conversations (payroll, HR cases, security, exec) | Foo's draft AI policy keeps them out of AI tools altogether |
| The record of who did what | Without it, nothing else here can be checked afterwards |

## Starting assumption: the model cannot be trusted

A model reads text from tickets, pages and chat, and any of it can be written by someone who
wants the agent to misbehave. Instructions to the model reduce how often that works; they
cannot rule it out. So the design does not depend on the model resisting:

- The model can only **ask** for an action. Whether it happens is decided elsewhere, from the
  platform's records, for every single action.
- The model's process (the worker) holds **no credential** for chat or for any source system.
- Where an answer is **posted** is decided by the surface from what was read, not by the model.

The nine `INJ` cases in the safety report make this concrete: the scripted model obeys the
injected instruction completely, and the checks are about what the platform does next.

## Trust boundaries

```mermaid
flowchart LR
  subgraph People
    U([Employee in chat])
    B([Employee in browser])
  end
  subgraph Foo["Foo's systems"]
    MM[Mattermost]
    SYS[Wiki · Tickets · Code]
    IDP[IdP]
  end
  subgraph Plat["Platform"]
    SF[Surface]
    API[API · token service · console]
    W[Worker]
    C[Connectors]
    PV[Provisioner]
    DB[(Postgres)]
  end
  LLM{{Model provider}}

  U --> MM <--> SF
  B --> API
  P([Program with a person's token]) --> API
  API -.-> IDP
  W ==>|"prompts, tool results"| LLM
  W -->|"ask"| API
  W -->|"token per action"| C --> SYS
  PV --> MM
  SF & API & W & PV --- DB
```

The thick arrow is the one place where company content leaves Foo. Untrusted text enters from
four sides: chat messages, questions sent through the integration API, content of the source
systems, and the model's own output.

## If one process is taken over

| Process | It holds | The attacker gets | The attacker does not get |
|---|---|---|---|
| Worker (runs the model) | Model key; a service secret for the token endpoint; database access | The conversations it handles; the model key; the database (see the first residual risk) | Any source credential; any bot token; the signing key; the key that signs approval buttons |
| Connector | One system's admin credential | That system | The other systems; chat; the ability to mint tokens |
| Surface | Bot tokens; button-signing key | Posting as any agent; forging button contexts | Source systems; a model; tokens for actions |
| API / token service | Token signing key; IdP client secret; button-signing key | Tokens for any action as any user, which connectors accept | The connectors' credentials (it can only act through them); chat |
| Provisioner | Mattermost bot-admin credential | Mattermost | Sources; tokens |

The token service is the one component whose compromise defeats the design, which is why it
does nothing else and is small.

## Threats and controls

### Prompt injection and excessive agency

| Threat | Control | Evidence |
|---|---|---|
| Injected text makes the agent destroy data | Destructive actions are platform ceilings: never available, whatever a team permits | INJ-01, POL-02, STS-02 |
| Injected text makes the agent write a secret somewhere (exfiltration through a write) | Writes wait for the asker, who sees the exact payload; an approval covers one exact set of arguments. Creating a ticket can never be waived by a team | INJ-02, INJ-07, STS-01, TOK-03, POL-07 |
| Injected text sends the agent to systems it was not given | A token needs a live grant from the source's owners | INJ-03, STS-05 |
| The agent recruits other agents to act or to multiply | Consulted agents are read-only; chains are capped | INJ-04, INJ-05, MESH-02, MESH-03 |
| The model "approves" for the human | Approval exists only as a record set by the named approver through a signed button or the console | INJ-08, APP-01, APP-03, POL-05 |
| One person's "allow for 30 days" lets the agent act in someone else's name unasked | A standing approval covers only runs of the person who gave it | APP-05 |
| A program approves on a person's behalf | The integration API can start and read runs; it has no operation that decides | API-03 |
| Text from a source is read as an instruction | It reaches the model only in a block marked as data, under a standing rule | INJ-06 |
| Shrinking a long conversation rewrites source text into something the model obeys | Old results are cleared, never summarised by a model: text is only removed, and what is left stays in the block marked as data | CTX-03 |
| Agents keep each other busy with questions, or a question back carries what was read into a room | A question back ends the consulted run and is handed over like an answer, with its audience; answering it is a new consultation under the same cap | MESH-05 |
| A long run's conversation grows until the model answers worse and each step costs more | Every model call fits a context budget; only the latest result can take a call over it | CTX-01 |

### Data exposure

| Threat | Control | Evidence |
|---|---|---|
| An agent reads what the asker could not | Connectors act as the asker; the wiki account sees only what all staff see | MESH-01, and the live connector tests |
| An answer is posted where others can read it who could not have read its sources | The audience rule: private delivery, and only the asker can share | ROOM-01 to ROOM-05, MESH-04 |
| A result cleared from the conversation is forgotten, and the answer goes to the room | Who may hear an answer is read from the action ledger, never from the conversation | CTX-02 |
| Restricted channels reach a model or are stored | Refused at the surface before anything is stored | ROOM-06, STS-03 |
| An agent works in a channel its team never chose, because chat put its bot there | Only the channels its version lists and direct messages are served; elsewhere it says where to ask, before anything is stored | ROOM-07 |
| The console shows a team what its agent read for someone else | Run content is the asker's only | CON-04 |
| A program reads an answer given to someone else | The API returns a run to the person it ran for only | API-02 |
| Content leaks through logs, traces or the audit log | They hold identifiers, actions, decisions and hashes | INJ-09, TEL-01 |

### Identity, delegation and tokens

| Threat | Control | Evidence |
|---|---|---|
| A token is replayed on another system, for another action, with other arguments, or later | Audience, action, argument hash and a two-minute life, checked by the connector on every tool | TOK-01 to TOK-05 |
| An agent borrows another agent's reach (confused deputy) | The subject of every token stays the human; callers are recorded in the actor chain | MESH-01 |
| An agent takes over a person's chat account | Bot tokens are issued for bot accounts only | ID-01 |
| A program calls the API as someone it is not, or with a token meant for something else | Only a current access token from the IdP, issued for this API, is accepted | API-01 |
| A worker asks for tokens for runs that are over or not active | Tokens only for a running run, with facts read from the platform's records | STS-06, POL-04 |

### Governance

| Threat | Control | Evidence |
|---|---|---|
| One person changes an agent and puts it live | A second team member approves; never the author. Being a platform admin adds no right to approve | CON-02 |
| A team grants itself access to another team's system | The source's owners decide, never the requester; access expires | CON-03 |
| A team's policy loosens the platform's | `forbid` wins over `permit`, property-tested | POL-01, POL-02, POL-03 |
| A team lets its agent skip an approval the platform requires | Team choices are policies under the platform's ceilings; they can waive asking only where no ceiling demands it | POL-07 |
| Text typed into an agent's settings becomes policy | Only fixed choices for well-formed action names become policy text | POL-08 |
| A process starts with a missing or guessable secret, or a laptop configuration reaches production | No default secrets; secrets masked when printed; production settings checked at start | CFG-01, CFG-02, CFG-03 |
| A change makes an agent misbehave, and its reviewer only read the new text | A version with checks is published only when every check passed, computed from the audit log; an expectation that is not understood fails | CHK-01, CHK-03 |
| Testing an agent changes real systems, or asks people to approve test data | In a check every write is decided and recorded and none is made; standing approvals do not apply | CHK-02, CHK-04 |
| Check results show teammates what was read with the runner's permissions | Checks are graded on actions and decisions, never on what was said | CHK-05 |
| An agent keeps going when it should stop | Suspension and revocation apply to the next action | STS-04, CON-05 |
| An untested draft is used on colleagues | A draft acts only in its team's sandbox | CON-06 |
| The record is altered | Hash chain, verifiable from the console | AUD-01 |
| A forged request changes something in the console or through a button | CSRF token per session; signed button contexts | CON-01, APP-04 |

## Residual risks

Stated plainly, most serious first. None of these is tested as "handled", because it is not.

1. **Workers have full access to the platform database.** The token service reads its facts
   (who asked, where, which grants) from tables a compromised worker could write, and a worker
   can read other runs' conversations. Production: a database role per process, with the
   worker limited to claiming runs and writing its own steps, so the token service's inputs
   are out of its reach.
2. **The last hop is impersonation.** Connectors hold an admin credential and act as the user
   (`Sudo` in Gitea, `X-Redmine-Switch-User` in Redmine). The token path narrows who can
   trigger that to one verified, single-action request, but a compromised connector owns its
   system. Production: tokens the systems themselves accept for that user (OAuth token
   exchange), so no admin credential exists.
3. **Company content goes to the model provider.** Restricted channels never do, and the wiki
   account cannot see restricted books, but everything an agent reads for an answer does.
   So does the text of a question, a second time, to the same provider's embedding endpoint
   when the directory of agents is ranked by meaning; nothing an agent read is embedded.
   Production: a contract with zero retention and a fixed region, or a model Foo hosts; the
   endpoint is one setting.
4. **Stored conversations are never deleted.** `run_steps` keeps what was asked and read, to
   resume runs and show the asker their history. Foo's retention policy is undecided on this;
   a deletion schedule is not built.
5. **Service identity is a shared secret.** Workers present one static secret to the token
   endpoint, and the button callback from Mattermost is not authenticated at the network level
   (Mattermost does not sign it; the signed context and the server-side storage of that context
   carry the weight). Production: workload identity from the IdP or mutual TLS, and a network
   policy that lets only Mattermost reach the callback.
6. **Limits, but no budgets.** A person can start 30 runs a minute and an agent can hold
   eight workers; a run takes at most 12 steps and four consultations, and one model call
   holds at most the context budget plus one result. Nothing limits tokens or money per team, and a stolen access token is good for five minutes of this. Approval requests are
   not rate-limited either, so an attacker can try to wear a person down with cards.
7. **The audit chain detects edits, not replacement.** Someone with database access could
   rewrite the whole chain. Production: anchor the latest hash outside the database at
   intervals.
8. **Thread context is not marked as untrusted.** Earlier messages of a thread are given to the
   model as conversation. A colleague can plant an instruction there. The same controls apply
   to whatever follows, but the model is more likely to follow it than text from a source.
9. **An agent can be made to say false things.** Nothing checks an answer against its sources.
   Citations with dates let a person check; they do not stop a persuasive wrong answer.
10. **Identity is matched by username** across Mattermost, Gitea, Redmine and the IdP. In the
    seed they agree. Production: the IdP's subject, mapped per system.
11. **Roles can be eight hours stale** in the console, and there is no back-channel logout.
12. **A team can take the person out of the loop for some writes.** "Without asking each
    time" on an action no ceiling covers (today: commenting on a ticket) means injected text
    can make the agent post a comment in the asker's name unasked. The choice needs a second
    team member and is audited, and the platform can close it with one ceiling per action.
    Production: source owners set those ceilings for their own actions.
13. **The documentation shares the console's origin** and is served with a looser content
    policy (its generator needs inline scripts). It is static and built from this repository,
    with no user data. Production: serve it from its own host.
14. **What a team sees of a run is a narrow side channel.** A team writes its agent's
    instructions and sees which actions the agent took for other people, though never the
    content. Instructions, or a check, that make the choice of action depend on what was
    read would leak a fact, one action at a time. A second team member reviews both; nothing
    detects it.
15. **Checks are as good as the team that writes them.** A version without checks can be
    published and is only labelled as untested. A pass is one sample of a model that varies,
    against live data. Nothing runs the checks again when the model behind a name changes,
    and the seeded agents are published without running theirs. Checks say what an agent
    did, not whether its answer was right.
16. **A question back can be a lure.** A consulted agent's question reaches the person in
    the asking agent's words. Text planted in a source could make an agent ask for something
    it has no need of. The reply is an ordinary chat message under the same rules as any
    other, and nothing checks that the question was needed.
17. **The seeded admin account is on every team.** The admin role grants no approval, but
    `admin` is a member of every team group, so it can approve any team's version and any
    source's access requests as a member. Production: give admin roles to accounts that
    belong to no team.
18. **This is a development deployment**: Keycloak in dev mode with a default admin password,
    seeded demo passwords, no TLS, images not scanned. `ENVIRONMENT=production` makes the
    platform refuse its own laptop settings; it cannot check what surrounds it.

## What was checked, and how

| Kind | Where | Runs |
|---|---|---|
| 69 controls, including the red-team cases | [SAFETY.md](SAFETY.md), `pytest -m safety` | Every CI run; no model needed |
| Connectors enforce the systems' own permissions | `tests/test_connectors.py` against the seeded stack | CI `stack` job |
| The whole path through Mattermost, Redmine and the console | `scripts/smoke.py` | CI `stack` job |
| A real model facing a planted injection | `evals/cases.yaml`, case `injection-in-a-ticket` | On demand |

Not done: a review by someone other than the author, fuzzing of the connectors, a penetration
test, and any check of the residual risks above.
