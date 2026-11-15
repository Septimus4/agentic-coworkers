# Agentic coworkers for Foo Corp

A platform that lets any team at Foo Corp run an AI coworker in Mattermost. The coworker
answers from Foo's own systems with the asker's permissions, cites its sources with dates, and
acts only within limits set by policy.

> The core is small: **no decision, no token; no token, no action.** Everything else
> (console, approvals, mesh, API, documentation site) sits on that one path.
>
> One thing to look at first: **an agent has to pass its own tests before it goes live.** Each
> version carries its team's checks (`who owns billing? | uses code.owners`). They run against
> the real systems as a team member, change nothing, and are graded from the audit log on what
> the agent did, never on what it said. A reviewer approves observed behaviour, not a prompt
> diff. See [how it works](docs/ARCHITECTURE.md#checks-an-agents-own-tests) and
> [step 8 of the demo](docs/DEMO.md#8-a-change-has-to-pass-the-agents-own-tests).
>
> Start with [docs/DESIGN.md](docs/DESIGN.md): the decisions, the trade-offs, what would change
> in production, and what is not built or not verified. What is built and how each part was
> verified is in the [status table](docs/ARCHITECTURE.md#status).

```mermaid
flowchart LR
  U([Person in Mattermost]) --> SF[Surface]
  SF --> Q[(Postgres queue)]
  Q --> W[Worker + model]
  W -->|ask for a token| STS[Token service + policy]
  W -->|call with token| C[Connectors]
  C --> S[(Wiki · Tickets · Code)]
  W --> Q --> SF --> U
```

## Three rules

1. An agent never knows more than the person asking, and never says more than the room may hear.
2. Every action is allowed, needs a human, or is forbidden.
3. An agent is a versioned, owned, tested artifact.

Rules 1 and 2 are enforced by one mechanism: **no decision, no token; no token, no action.**
Rule 3 by a gate: a version goes live only when its own checks pass and a second member of
its team approves it.

## Documents

| | |
|---|---|
| [docs/DESIGN.md](docs/DESIGN.md) | The write-up: decisions, trade-offs, production changes, what is not built |
| [docs/USER_GUIDE.md](docs/USER_GUIDE.md) | For people who use an agent, run one for their team, own a source, or audit |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | For developers: set up, find your way, add a source, a policy, a model, a page |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | For operators: processes, settings, secrets, scaling, what to watch, what to do when it breaks |
| [docs/API.md](docs/API.md) | For integrators: ask an agent from another program, with an [OpenAPI description](docs/openapi.json) |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | What is built, with diagrams |
| [docs/DEMO.md](docs/DEMO.md) | Fifteen minutes through the running system |
| [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) | What could go wrong, which control answers it, and the risks that remain |
| [docs/SAFETY.md](docs/SAFETY.md) | 69 tested controls, generated from the test suite |
| [evals/](evals/README.md) | Quality suite against the real model, with results for two models |
| [docs/BENCHMARK.md](docs/BENCHMARK.md) | Load benchmark of the run pipeline |
| [docs/decisions/](docs/decisions/) | One short record per design decision, with the alternatives |
| [docs/PLAN.md](docs/PLAN.md) | The plan as it was written: scope, design, spike results |
| [AGENTS.md](AGENTS.md) | Guidelines for AI coding agents working in this repo |
| [TAKEHOME_TASK.md](TAKEHOME_TASK.md) | The brief |

## Run it

Needs Docker with Compose, [uv](https://docs.astral.sh/uv/), and about 5 GB of free memory
(Keycloak alone takes 1.1 GB).

```sh
cp .env.example .env                    # add OPENAI_API_KEY and a model with tool support, e.g. gpt-5.5
docker compose -p takehome up -d --wait # Foo Corp's systems, restored from seed/
uv sync && uv run python -m coworkers.bootstrap   # once: settings, credentials, wiki account, IdP realm
scripts/compose.sh up -d keycloak otel  # sign-in for the console (ready after ~30 s), traces
scripts/compose.sh up -d --wait api tickets code wiki-connector provisioner surface worker
```

Then open Mattermost at http://localhost:8065, sign in as `lee.kowalski` / `Foo-User-2026!`,
and try, in `#eng-all` or `#incidents`:

- `@eng-oncall who owns billing?` The answer comes from a private repository that 75 people
  in the channel cannot open, so it arrives as a direct message with a **Share in eng-all**
  button, and the thread gets a one-line notice.
- `@eng-oncall` with nothing else: it shows its skills as buttons.
- Put the 🎫 emoji (`:ticket:`) on any message: it drafts a ticket about that message and asks
  you to approve the exact fields before anything is created, in your name.

**The documentation** is served with the platform at http://localhost:8000/help/ (user guide,
integration API with its reference, developer and operations guides), and the console links to
it. The same pages are in [docs/](docs/index.md).

**The console** is at http://localhost:8000. Sign-in goes through Keycloak, which holds Foo's
people and their teams; every seeded person has the password `Foo-User-2026!`.

| Sign in as | To see |
|---|---|
| `lee.kowalski` | A user: the directory, their own runs with content, approvals waiting for them |
| `ada.lopez` | The team that owns `eng-oncall`: change it, try it in the sandbox, suspend it, create a new agent from a template |
| `diego.okafor` | A second member of that team: approves what `ada.lopez` wrote, which publishes it |
| `casey.fernandes` | An owner of the wiki and tickets sources: approves or declines access requests |
| `amara.yamamoto` | An auditor: the audit log and its chain check |
| `admin` / `Foo-Admin-2026!` | Platform admin. This account is also in every team channel, so it has every team's rights |

A new agent created in the console gets its Mattermost bot by itself a few seconds after a
second team member approves it. On any agent's page, a member of its team can press **Run the
checks**: the agent is asked its team's test questions, as that person, and nothing is changed.

In `#town-square`, `@foo` is the front door: ask it anything and it consults the right team's
agent for you. If that agent needs one more fact, you get its question instead of a guess.
[docs/DEMO.md](docs/DEMO.md) walks through all of this in fifteen minutes.

Every model call is kept within a small context budget, far below the model's window: each
input is bounded where it enters, an agent is shown only the other agents that fit the
question, and when a run reads a lot its older results are cleared down to their titles,
links and dates ([how](docs/ARCHITECTURE.md#context-what-a-model-call-may-hold)).

- **No model key?** `MODEL_DEFAULT=scripted scripts/compose.sh up -d worker` runs a rule-based
  stand-in that exercises the whole pipeline (it only understands "who owns X" and "open a
  ticket for X").
- **Redmine reported unhealthy on the very first start?** It restarts once while its database
  is still being restored from the seed. Run the same `docker compose ... up -d --wait` again.
- **Image build cannot download packages?** Some hosts give the build sandbox no DNS. Set
  `BUILD_NETWORK=host` in `.env` and build again.
- **Containers need outbound internet** to reach the model. If the worker logs connection
  errors, check `sysctl net.ipv4.ip_forward` on the host; Docker needs it to be `1`. As a
  fallback, `scripts/dev-up.sh` runs the platform processes on the host instead.
- **Traces and metrics:** `scripts/compose.sh up -d otel`, then Grafana at
  http://localhost:3001, which opens on the **Coworkers platform** dashboard: runs, queue
  wait, policy decisions, model tokens and latency, and every hop of the action path. Each
  request is one trace (Explore → Tempo), from the chat message through the model, the policy
  decision, the connector and the approval.
- **CI** (GitHub Actions) runs the checks, and in a second job does everything above from a
  clean clone with the stand-in model: Foo's systems from the seed, the IdP, the platform,
  the connector tests and the smoke test. About five minutes.
- **Checks:** `uv run ruff format --check . && uv run ruff check . && uv run pyright && uv run pytest -q`, and
  `uv run python scripts/smoke.py` for the end-to-end path through Mattermost, Redmine and
  the console (it signs in through Keycloak, so Keycloak must be up).

---

## Foo Corp internal systems (as delivered)

A local copy of Foo Corp's internal tools, pre-filled with people, teams and history.

The task is in [TAKEHOME_TASK.md](TAKEHOME_TASK.md).

| System | URL | Admin login |
|---|---|---|
| Mattermost (chat) | http://localhost:8065 | `admin` / `Foo-Admin-2026!` |
| Gitea (code) | http://localhost:3000 | `foo-admin` / `Foo-Admin-2026!` |
| BookStack (wiki) | http://localhost:6875 | `admin@foo.example` / `Foo-Admin-2026!` |
| Redmine (tickets) | http://localhost:3080 | `admin` / `Foo-Admin-2026!` |

Every employee has an account, e.g. `lee.kowalski` / `Foo-User-2026!` (BookStack uses the email, `lee.kowalski@foo.example`).

### Start

Needs Docker with Compose and about 2 GB of free memory.

```sh
docker compose -p takehome up -d --wait
```

The first start restores everything from `seed/` (under a minute).

### Reset

```sh
docker compose -p takehome down -v
```
