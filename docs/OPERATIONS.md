# Operations

How to run the platform: its processes, settings and secrets, how to scale it, what to watch,
and what to do when something is wrong. This describes the Compose deployment in this
repository, which is a development setup. What a production deployment needs on top is listed
at the end and in the [notes for reviewers](../REVIEWER_NOTES.md#what-i-would-change-for-production).

## Processes

One image, one process per service. `scripts/compose.sh` is `docker compose` with Foo's stack
and the platform overlay (`deploy/compose.platform.yml`).

| Service | What it does | Holds | Scale |
|---|---|---|---|
| `api` | Token service, button callback, console, integration API, this documentation at `/help` | Token signing key, button key, IdP client secret | Stateless; several behind a load balancer |
| `worker` | Claims runs and runs the model | Model key, service secret | `--scale worker=N` |
| `surface` | Listens in Mattermost, delivers answers | Bot tokens (encrypted at rest), button key | Replicas for failover; each bot has one listener |
| `tickets`, `code`, `wiki-connector` | MCP servers in front of Redmine, Gitea, BookStack | That system's credential only | Stateless |
| `provisioner` | Creates the Mattermost bot of each published agent | Mattermost admin credential | One |
| `sync` | Loads `sources/` and `agents/` into the registry, then exits | Token signing key (read-only) | Runs once per start |
| `platform-db` | Postgres: registry, queue, audit log | | One |
| `keycloak` | Stand-in for Foo's identity provider | | |
| `otel` | Traces and metrics with Grafana | | |

Each service reads only its own file under `deploy/.secrets/`. The worker never gets the
surface's, the button key or a connector's file.

## Start, stop, update

```sh
docker compose -p takehome up -d --wait           # Foo's systems
uv run python -m coworkers.bootstrap              # once per fresh stack
scripts/compose.sh up -d keycloak otel
scripts/compose.sh up -d --wait api tickets code wiki-connector provisioner surface worker
```

| To | Run |
|---|---|
| See what is running | `scripts/compose.sh ps` |
| Follow a process | `scripts/compose.sh logs -f worker` |
| Deploy a code change | `scripts/compose.sh build api` then `scripts/compose.sh up -d` |
| Reload manifests in `sources/` and `agents/` | `scripts/compose.sh run --rm sync` |
| Stop the platform, keep the data | `scripts/compose.sh stop` |
| Check it end to end | `uv run python scripts/smoke.py` |

The database schema is applied by each process when it starts. It only adds what is missing,
under a lock, so several replicas can start together.

`docker compose down -v` deletes every volume, including the audit log and Foo's seeded data.

## Settings

Set in `.env` (or the environment of a service). Defaults are in `src/coworkers/config.py`.

| Setting | Meaning | Default |
|---|---|---|
| `OPENAI_BASE_URL`, `OPENAI_API_KEY` | Any endpoint that speaks the chat-completions format | none |
| `MODEL_DEFAULT` | Model name. `scripted` runs a rule-based stand-in with no provider | `gpt-5.5` |
| `MODEL_ALIASES` | More models teams may pick for their agent, as JSON: `{"fast": "gpt-5.4-mini"}` | none |
| `WORKER_CONCURRENCY` | Runs one worker process handles at a time | `4` |
| `AGENT_MAX_RUNNING` | Runs one agent may have in progress while other agents' runs wait | `8` |
| `RUNS_PER_PERSON_PER_MINUTE` | Runs one person may start per minute, in chat and the API | `30` |
| `ENVIRONMENT` | `production` refuses plain HTTP, the default database password and the stand-in model | `development` |
| `SECRETS_DIR` | Directory with one file per secret, named after it (`service_secret`, …) | unset |
| `PLATFORM_DB_PASSWORD` | Password of the platform database in Compose | `coworkers` |
| `RUN_MAX_STEPS` | Model turns one run may take | `12` |
| `EMBEDDING_MODEL` | Finds agents in the directory by meaning, on the same endpoint as the chat model. Empty: by words only | `text-embedding-3-small` |
| `EMBEDDING_DIMENSIONS` | Size of the vectors asked for; `0` for the model's own | `256` |
| `RUN_CONTEXT_TOKENS` | What one model call may hold. Older results are cleared to fit; keep it far below the model's window | `16000` |
| `RUN_LEASE_SECONDS` | How long a worker may hold a run without renewing | `60` |
| `SCRIPTED_DELAY_MS` | Latency the stand-in model simulates per call, for load tests | `0` |
| `CONSOLE_URL` | The console's address as browsers see it | `http://localhost:8000` |
| `OIDC_ISSUER` | The identity provider as browsers and tokens name it | `http://localhost:8180/realms/foo` |
| `OIDC_INTERNAL_URL` | How the API reaches the identity provider, if different | unset |
| `COOKIE_SECURE` | Set to `true` behind TLS | `false` |
| `ADMIN_GROUP`, `AUDITOR_GROUPS` | IdP groups that make a platform admin or an auditor | see `config.py` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Where traces and metrics go. Unset: nothing is exported | set in the overlay |
| `CONSOLE_PORT`, `KEYCLOAK_PORT`, `GRAFANA_PORT` | Host ports | `8000`, `8180`, `3001` |
| `BUILD_NETWORK` | `host` if the image build cannot resolve names | unset |

## Secrets

Three rules hold everywhere:

- **A missing secret stops the process at start**, with the secret's name. Nothing falls back
  to a built-in value.
- **Secrets are never printed.** They are masked in logs, tracebacks and error pages.
- **Each process is given only its own.**

In production, do not use the files below. Mount each secret as a file and point `SECRETS_DIR`
at the directory (Docker secrets, a Kubernetes secret volume, or a vault agent), or inject
them as environment variables from the orchestrator's secret store. Both are read the same
way.

On a development machine:

`bootstrap` generates them under `deploy/.secrets/`, one file per process, and keeps the
platform's own secrets when it runs again. It does issue new credentials for the three
connectors each time, so restart `tickets`, `code` and `wiki-connector` after rerunning it.
The directory and `.env` are git-ignored.

| File | Contents | Read by |
|---|---|---|
| `service.env` | Secret that workers present to the token endpoint | `api`, `worker` |
| `actions.env` | Key that signs chat buttons | `api`, `surface` |
| `surface.env` | Key that encrypts bot tokens in the database | `surface`, `provisioner` |
| `console.env` | IdP client secret, session signing secret | `api` |
| `mattermost-admin.env` | Mattermost admin credential | `provisioner` |
| `tickets.env`, `code.env`, `wiki.env` | One system's credential each | That connector |
| `sts-key.json` | Private key that signs action tokens | `api` |

**To rotate one**: delete the file, rerun `bootstrap`, and restart the services that read it.
Rotating `sts-key.json` invalidates tokens in flight (they live two minutes). Rotating
`surface.env` makes stored bot tokens unreadable: restart `provisioner` afterwards so it
issues new ones. There is no overlap period for the old key; see the production list.

## Scaling

- **Surface.** Run two or more replicas for failover: `--scale surface=2`. Each bot is listened
  to by exactly one replica; when that replica stops, another takes its bots within seconds.
  All replicas deliver. Bots are not rebalanced, so the first replica to start holds them all.
- **Sharing between teams.** While other teams have runs waiting, no agent holds more than
  `AGENT_MAX_RUNNING` workers; when nobody else waits, a busy agent takes the idle ones
  ([decision 0020](decisions/0020-per-agent-cap-only-while-others-wait.md)). No person starts
  more than `RUNS_PER_PERSON_PER_MINUTE` runs. The cap is how many workers a team keeps while
  others queue, so there is no need to raise it as you add workers.
- **Workers** are the main thing that needs scaling for load. Capacity is
  `workers × WORKER_CONCURRENCY` runs at a time; a run takes as long as its model calls.
  [BENCHMARK.md](BENCHMARK.md) measured 0.32 runs per second per slot at 3 s of model time,
  89% of linear at 192 slots (55 runs per second), where Foo's Gitea saturates.
- **Database connections** are the first limit: each worker process keeps up to ten. The
  platform database allows 300, about 25 workers; at Postgres' default of 100 the ninth
  worker of 8 fails with "too many clients". Beyond 25 workers, put PgBouncer in transaction
  mode in front of Postgres rather than raising the limit further.

  ```sh
  scripts/compose.sh up -d --scale worker=4 worker
  ```
- A run that waits for a person or another agent holds no worker.
- A worker that dies loses nothing: its runs become claimable when the lease runs out. The
  conversation is saved before each action and every action is recorded, so the next worker
  continues where it stopped and does not repeat a change. A run that kills its worker three
  times is ended with an apology to the person.
- On `SIGTERM` a worker stops taking runs and finishes the ones in hand (30 s grace in
  Compose).
- If Mattermost is briefly unreachable, answers wait and are retried every 15 seconds for
  ten minutes; after that they are dropped and logged.

## What to watch

Grafana is at http://localhost:3001 and opens on the **Coworkers platform** dashboard. It is
provisioned from [`deploy/grafana/coworkers.json`](../deploy/grafana/coworkers.json) when the
`otel` container starts; change that file, not only the copy in Grafana, then
`docker restart takehome-otel-1` to load it (a restart keeps the data; recreating does not). A test checks that it
reads only metrics the platform emits.

| Row | Answers |
|---|---|
| Overview | Is it answering: runs finished, failure share, run time, queue wait, denials, tokens |
| Runs and capacity | Outcomes over time, queue wait p50/p95 (the signal to add workers), run time per agent |
| Policy | Decisions by effect; which actions were denied, and which went to a person |
| Model | Tokens per model, provider latency, context clearing |
| Hops | Tool calls, connector latency, errors per hop, the token endpoint, chat in and out, console and API |
| Traces | Recent failed requests, each one click from its full trace |

Filter by agent at the top. Panels for the surface and the connectors come from span metrics
that Tempo derives from traces, so they appear only when traces are exported. Explore → Tempo
searches traces, Explore → Prometheus the raw metrics:

| Metric | Watch for |
|---|---|
| `coworkers.queue.wait` | Rising: add workers |
| `coworkers.run.duration` | Rising with a flat queue: the model provider is slow |
| `coworkers.runs` by `outcome` | A growing share of failures |
| `coworkers.decisions` by `effect` | A jump in `deny`: a policy change, a missing grant, or an agent being steered |
| `gen_ai.client.token.usage` | Cost |
| `coworkers.context.results_cleared` | Rising: runs read more than the context budget holds. Look at the agents concerned before raising `RUN_CONTEXT_TOKENS` |

No alert rules are shipped. Grafana's data lives in the `otel` container and is lost when it is
recreated. Logs are plain text on standard output and are not linked to traces.

## When something is wrong

**Stop one agent now.** Console → the agent's page → **Suspend** (its team, or a platform
admin). It stops listening within seconds, and a run in progress gets no further token.

**Stop everything.** `scripts/compose.sh stop worker surface`. Nothing can act without the
token service either: `scripts/compose.sh stop api`.

**End an agent's access to one system.** Console → **Sources** → end the grant. It applies to
the next action.

| Symptom | Likely cause | Check |
|---|---|---|
| Bots do not answer | `surface` or `worker` down; agent suspended | `scripts/compose.sh ps`, the agent's page |
| Runs fail at once | Model endpoint unreachable or key missing | `scripts/compose.sh logs worker` |
| Worker logs connection errors to the model | Containers have no outbound route | `sysctl net.ipv4.ip_forward` must be `1` on the host |
| Every action is refused | Token service cannot read its records, or a connector's grant ended | The run page lists the policy that refused |
| An agent reads the same page twice in one run | The page was cleared from its conversation to fit the context budget | The run's page shows how many results were cleared; `RUN_CONTEXT_TOKENS` |
| The front door says no agent fits | The right agent's one-line description says too little; or the worker logs "embedding failed" and agents are matched by words only | The agent's page → **Change** → **What it is for**; `scripts/compose.sh logs worker` |
| A version cannot be approved | Its checks have not all passed for that version | The **Checks** table on the agent's page shows what the agent did per check |
| A bot replies that it is not set up for a channel | That channel is not in the agent's version; Mattermost adds every bot to `town-square` and `off-topic` | The agent's page → **Change** → **Channels** |
| A new agent has no bot | `provisioner` down, or the name belongs to a person | The agent's page shows the error |
| Console sign-in loops or fails | Keycloak still starting, or realm not imported | `scripts/compose.sh logs keycloak` |
| Redmine unhealthy on first start | It restarts once during the seed restore | Run the `up` command again |
| Audit **Verify chain** reports a break | A row was changed outside the platform | Treat as an incident: the page names the first altered event |

## Data

Everything is in the `platform-db` Postgres.

| Table | Holds | Sensitive |
|---|---|---|
| `agents`, `agent_versions`, `sources`, `grants` | The registry | No |
| `agent_index` | Search vectors of live agents, rebuilt when missing | No |
| `runs`, `run_steps`, `actions`, `outbox` | Work in progress and history, **including what people asked and what agents read** | Yes |
| `approvals` | Requests to people, with the exact payload | Yes |
| `audit_events` | The record: ids, decisions and hashes, no content | Integrity matters |
| `bot_credentials` | Bot tokens, encrypted | Yes |
| `console_sessions` | Signed-in console sessions | Yes |

Back up with `pg_dump`. Nothing deletes old runs yet: there is no retention job.

## Not suitable for production as it is

Keycloak runs in development mode with a known admin password; people in the seed share one
password; there is no TLS in front of anything; all processes use one database role; images
are not scanned or signed. Set `ENVIRONMENT=production` and the platform itself refuses the
settings that are only fit for a laptop, but it cannot check what is around it. The full list, with the remedies, is in
[THREAT_MODEL.md](THREAT_MODEL.md#residual-risks).
