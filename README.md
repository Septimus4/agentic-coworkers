# Agentic coworkers for Foo Corp

A platform that lets any team at Foo Corp run an AI coworker in Mattermost. The coworker
answers from Foo's own systems with the asker's permissions, cites its sources with dates, and
acts only within limits set by policy.

> Status: work in progress (day 1 of 3). What is built today is listed in
> [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#status).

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

Enforced by one mechanism: **no decision, no token; no token, no action.**

## Documents

| | |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | What is built, with diagrams |
| [docs/PLAN.md](docs/PLAN.md) | Target design, scope, schedule, spike results |
| [docs/decisions/](docs/decisions/) | Design decisions, trade-offs, what changes in production |
| [AGENTS.md](AGENTS.md) | Guidelines for AI coding agents working in this repo |
| [TAKEHOME_TASK.md](TAKEHOME_TASK.md) | The brief |

## Run it (development)

Needs Docker with Compose, [uv](https://docs.astral.sh/uv/), and about 3.5 GB of free memory.

```sh
cp .env.example .env        # add OPENAI_API_KEY and a model that supports tools, e.g. gpt-5.5
docker compose -p takehome -f docker-compose.yml -f deploy/compose.platform.yml up -d --wait \
  postgres mattermost gitea wiki redmine platform-db
uv sync
uv run python -m coworkers.bootstrap   # once: Mattermost settings, connector credentials
scripts/dev-up.sh                      # API, connectors, surface, worker
```

Then open Mattermost at http://localhost:8065, sign in as `lee.kowalski` / `Foo-User-2026!`,
and in `#eng-all` write `@eng-oncall who owns billing?`.

Stop with `scripts/dev-down.sh`. Checks: `uv run ruff check . && uv run pyright && uv run pytest -q`.

The platform processes run on the host for now; containers for them come next.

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
