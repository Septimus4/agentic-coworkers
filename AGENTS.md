# Guidelines for coding agents

Read this before changing anything. It applies to any AI coding assistant working in this
repository, and it is a fair summary for a human contributor too.

## What this is

A platform that lets teams at Foo Corp run "agentic coworkers" in Mattermost. Start with
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (what exists, with diagrams), then
[docs/PLAN.md](docs/PLAN.md) (the target as planned) and [docs/decisions/](docs/decisions/)
(why things are the way they are).

## Invariants you must not break

These are the point of the project. A change that weakens one is wrong even if tests pass.

1. **Every action goes through the action gateway.** Nothing calls a connector or a source
   system directly. No decision, no token; no token, no action.
2. **The worker holds no chat or source credentials.** It replies through the `outbox` table
   and reaches sources only with a per-action token. Do not import bot tokens, connector
   secrets or the signing key into `worker.py` or `agent/`.
3. **Restricted venues are refused before anything is stored or sent to a model.** The check
   lives in the surface, ahead of `queue.enqueue`.
4. **Platform `forbid` policies are ceilings.** Never add a `permit` that depends on bypassing
   one, and never loosen a policy or a safe default to make a test pass.
5. **Connectors verify the token for audience, action and argument hash on every tool**, then
   act as the token's subject. A new tool starts with `connector.authorize(...)`.
6. **An answer never reaches people who could not have read its sources.** Every item a
   connector returns states its `audience` (`everyone` only if every employee can open it).
   The surface, not the model or the worker, decides where an answer is posted; only the asker
   can share a private answer into a room. Never default an item to `everyone`.
7. **Tool results are untrusted data.** Never turn text from a source system into instructions,
   prompts or policy.
8. **The audit log is append-only.** No updates, no deletes, no content: references and hashes.
9. **Nobody approves what they asked for, and content follows the asker.** In the console, an
   agent version is approved by a second team member and access by the source's owners, never
   by the requester. What a run said or read is shown only to the person who asked. Every
   console change checks its rule in `console/access.py` and writes an audit event.
10. **Foo's files are not edited.** `docker-compose.yml`, `seed/`, `postgres-init/`, `wiki-init/`
   stay as delivered. Configure Foo's systems through their admin APIs in `bootstrap.py`.

If a task seems to require breaking one of these, stop and say so instead of working around it.

## Layout

```
src/coworkers/
  policy/        Cedar decision engine (allow / ask / deny); a team's choices as policies
  sts/           delegation tokens, token service, HTTP client for workers
  store/         schema.sql, tables.py (the tables, for queries), run queue, audit log
  model/         Model interface, chat-completions adapter, embeddings, scripted model
  agent/         loop, action gateway, system prompt, context budget
  connectors/    MCP servers: tickets (Redmine), code (Gitea), wiki (BookStack)
  surface/       Mattermost surface: intake, venue floor, outbox delivery
  api/           control plane: token endpoint, button callback, serves the console (app.py);
                 integration API for other programs, with its OpenAPI description (v1.py)
  console/       web console: sign-in (auth.py), rules (access.py), pages (views.py),
                 changes (actions.py), Jinja templates, static files, agent templates
  provision.py   gives each published agent its Mattermost bot; only holder of the admin token
  approvals.py   human decisions: signed buttons, approver check, standing grants
  audience.py    the audience rule: which runs are restricted, and sharing by the asker
  skills.py      skills on an agent version; runs started from a button
  checks.py      an agent version's own tests: parsing, grading from the audit log, the gate
  mesh.py        agents.ask: one agent consulting another, as a parked run
  telemetry.py   tracing and metrics (OpenTelemetry); no content in spans
  worker.py      claims runs, runs the loop
  sync.py        loads the manifests under sources/ and agents/ into the registry
  bootstrap.py   one-off setup against the Foo stack
policies/        *.cedar          sources/  *.yaml          agents/  *.yaml
tests/           one file per module; tests marked `safety` feed docs/SAFETY.md
evals/           quality cases and runner (real model), baseline, reports
docs/            ARCHITECTURE.md, DESIGN.md, THREAT_MODEL.md, SAFETY.md (generated),
                 BENCHMARK.md, PLAN.md, decisions/
website/         Docusaurus site over docs/, built into the image and served at /help
deploy/          compose overlay; .secrets/ and keycloak/ are generated and git-ignored
```

## Commands

```bash
uv sync                                   # install
uv run ruff format . && uv run ruff check .
uv run pyright
uv run pytest -q                          # all tests
uv run pytest -q tests/test_policy.py     # one file

# Run it (containers)
docker compose -p takehome up -d --wait   # Foo's stack
uv run python -m coworkers.bootstrap      # once per fresh stack; writes deploy/.secrets/*.env
scripts/compose.sh up -d keycloak otel    # IdP for console sign-in (~30 s), traces and metrics
scripts/compose.sh up -d --wait api tickets code wiki-connector provisioner surface worker
scripts/compose.sh logs -f worker         # scripts/compose.sh = compose with the platform overlay
scripts/compose.sh build api              # rebuild the image after code changes
uv run python scripts/smoke.py            # end-to-end check through Mattermost

# Or on the host, for quick iteration
scripts/dev-up.sh ; scripts/dev-down.sh   # logs in .run/
```

All four checks (format, lint, types, tests) must pass before a commit. CI runs the same in
its `checks` job; its `stack` job starts Foo's systems from the seed, the IdP and the platform
with the stand-in model, then runs the connector tests and `scripts/smoke.py`.

## How to work here

- **Small, scoped commits in Conventional Commits form**: `feat(policy): …`, `fix(connectors): …`,
  `docs: …`, `test: …`, `build: …`, `chore: …`. One concern per commit. Never a catch-all.
- **Document as you go.** A change that alters behaviour, a process boundary, a table or a flow
  updates `docs/ARCHITECTURE.md` in the same commit, including its status table. Diagrams are
  Mermaid, in the Markdown, never images. A design choice with a real alternative gets a short
  record in `docs/decisions/`.
- **Docs are also a site.** A new page in `docs/` goes into `website/sidebars.js`. Keep pages
  plain Markdown (no MDX); a broken link between pages fails the image build.
- **Keep the threat model true.** A new process, credential or trust boundary, and any change
  that closes or opens one of its residual risks, updates `docs/THREAT_MODEL.md` in the same
  commit. A new control gets a `safety` test and its row there.
- **Tests come with the code.** Security properties get a test that would fail if the property
  broke (see `tests/test_policy.py`, `tests/test_tokens.py`, `tests/test_token_service.py`).
  Prefer property-based tests (Hypothesis) for invariants.
- **Be honest in docs and messages.** State what is built, what is verified and how, and what
  is not. Do not describe planned work as done.
- **Keep it small.** No new dependency, process or table without a reason written down. Prefer
  deleting code to adding options.
- **Comments say why**, not what. Module docstrings state the module's job and its limits.

## Testing notes

- Database tests need the platform Postgres (`platform-db`, port 5433) and run in their own
  database, `coworkers_test`, which they truncate. They skip if Postgres is down.
- `tests/test_connectors.py` runs against the live Foo stack with real tokens and skips when
  the stack or the connector secrets under `deploy/.secrets/` are missing. CI runs it in the
  `stack` job.
- `uv run python scripts/smoke.py` is the end-to-end check through the real Mattermost: a
  question, an approval card, a wrong-user click, the approval, and the ticket in Redmine.
  Then it signs in to the console through Keycloak as two people, checks their roles, and
  suspends and resumes the agent. Run it after any change to the surface, worker, approvals,
  token service, connectors, provisioner or console sign-in.
- A test that proves a security property carries `@pytest.mark.safety(id, threat, control)`.
  After adding or changing one, regenerate the report:
  `uv run pytest -q -m safety --safety-report=docs/SAFETY.md`. CI fails if it is out of date.
- `evals/quality.py` asks the real model 16 questions through Mattermost (about 60 model
  calls). Ask the user before running it; it is not part of CI.
- Model tests never call a provider. Use `ScriptedModel`; do not add tests that need an API key.
- `MODEL_DEFAULT=scripted` selects `rule_based` in `model/scripted.py`: use it for end-to-end
  checks that must not depend on a provider.

## Things that will bite you

- **`mcp` is version 2.x.** `FastMCP` is now `mcp.server.mcpserver.MCPServer`; type fields are
  snake_case (`read_only_hint`, `is_error`, `input_schema`); the HTTP client takes an
  `httpx2.AsyncClient`. Read the installed package before assuming an API.
- **Model endpoint.** The adapter speaks chat completions. OpenAI `gpt-6*` models reject tools
  there (they need the Responses API); `gpt-5.5` works.
- **Tool names on the wire** cannot contain dots; the adapter maps `tickets.search` ↔
  `tickets__search`. Action names elsewhere always use the dot.
- **Cedar reports policies by position** (`policy0`, …). The engine maps them to `@id`
  annotations; keep one `@id` per policy.
- **BookStack** has no API for creating tokens and ordinary users cannot use its API. The wiki
  connector uses one read-only service account whose token bootstrap inserts into the database.
- **Gitea** has accounts for about half of Foo's people. `Sudo` for anyone else is a 404, which
  means "no access", never "fall back to admin".
- **Leadership data does not exist in the seed.** The only channel admin is the system admin.
  Do not derive owners from channel admins.
- **Ports 8080 and 8081 are taken on the main dev machine.** Keycloak is published on 8180.
- **FastAPI and the MCP SDK already emit spans** and carry trace context (FastAPI from the
  `traceparent` header, MCP in `_meta`). Do not add middleware that does the same. Spans and
  metric labels must never hold message text, tool arguments, results or user names.
- **Containers need outbound internet for the model.** If the worker logs connection errors,
  check `sysctl net.ipv4.ip_forward` (Docker needs `1`) and tell the user; do not change host
  network settings yourself. `MODEL_DEFAULT=scripted` runs without a provider meanwhile.
- **The IdP has two addresses.** Browsers and the ID token use `OIDC_ISSUER`
  (`localhost:8180`); the API fetches keys and exchanges codes over `OIDC_INTERNAL_URL`.
  Keycloak imports the realm only when its container is created: after changing the realm in
  `bootstrap.py`, rerun bootstrap and recreate the `keycloak` container.
- **The integration API** (`api/v1.py`) is a mounted FastAPI app with its own state: the
  parent's lifespan sets `v1.app.state`. After changing a route or a model, regenerate
  `docs/openapi.json` (`uv run python -m coworkers.api.v1 > docs/openapi.json`); a test fails
  if it is out of date. It must never gain an operation that decides an approval.
- **Do not name a script like a standard module.** `scripts/` is first on `sys.path` when a
  script runs; a `scripts/token.py` broke every other script.
- **No SQL text.** Build queries with SQLAlchemy Core from `store/tables.py` and run them in
  `async with pool.begin() as conn:` (`pool` is an `AsyncEngine`); read rows with
  `fetch_one`/`fetch_all` from `store/db.py`. A new column goes into `schema.sql` *and*
  `tables.py`; `tests/test_tables.py` fails until both agree. Reuse `audience.restricted(r)`
  and `tables.live_grant()` instead of restating those conditions. Tests set up rows with the
  helpers in `tests/records.py`.
- **Read a secret with `settings.secret("name")`**, never the field. It fails at start when
  the secret is missing; do not add a fallback value. New secrets are `SecretStr`.
- **Team choices are policies.** A team's per-action settings reach the engine as Cedar text
  from `policy/team.py` (`decide(..., team=...)`). Do not read `manifest["permissions"]`
  anywhere else to decide what is allowed.
- **Checks are graded on the record.** `checks.py` reads actions and decisions from the audit
  log; do not add an expectation about what an answer says, which would show teammates
  something read in the runner's name. A check run carries `venue.check`; the token service
  decides its writes and performs none. Keep it that way: a check must never change anything.
- **Console handlers** take `user: Viewer` to read and `user: Actor` to change something
  (`Actor` also checks the CSRF token). Pages are served with a Content-Security-Policy that
  forbids inline scripts: put JavaScript in `console/static/`. Templates import their macros
  from `_macros.html`; macros defined in `base.html` are not visible in child blocks.
- **Console tests** override `auth.current_user` instead of signing in; see
  `tests/test_console.py`. Only `scripts/smoke.py` goes through Keycloak. Keycloak marks its
  cookies `Secure`, which browsers accept on localhost and `httpx` does not; the smoke test
  forwards them by hand.
- **Mattermost buttons.** Action ids may hold only letters and digits. A button's context is
  kept on the server and never sent to clients, which is why a signature inside it is enough.
  Bots cannot post ephemeral messages; private delivery is a direct message.
- **Almost everything in Gitea and the `eng` Redmine project is members-only**, so most answers
  of `eng-oncall` are delivered privately. That is the audience rule working, not a bug.
- **`docker compose up --wait` on Foo's stack can fail on a clean machine**: Redmine restarts
  once during the seed restore. CI polls for health instead; do not "fix" Foo's compose file.
- **Every policy request needs `delegated` and `writes` in its context** (and the mesh facts
  for `agents.ask`). Missing keys take the safe default, which denies. If everything is
  suddenly forbidden, a caller is not passing them.
- **`agents.ask` has no connector and no token.** The token service starts the consulted run
  itself; the answer arrives in the asking run's `actions` row. A consulted run has
  `venue.surface = "agent"`, never posts to chat and cannot write. `agents.find` is the same
  kind of action: the token service decides it and answers it from the registry. A consulted
  agent's reply that starts with `QUESTION:` is handed over as a question, not an answer.
- **Agents are found by words and by meaning** (`mesh.directory`). The vectors live in
  `agent_index` as plain arrays, written by workers at search time. The embedding client is
  `None` with the stand-in model: every caller must work without it. Tests use a stand-in
  embedder (`Meanings` in `tests/test_mesh.py`), never a provider. Do not index content of
  the sources on the platform: they are searched in place, as the asker.
- **Context is a budget.** Before every model call the loop clears old results to fit
  `RUN_CONTEXT_TOKENS` (`agent/context.py`). Do not add a model-written summary of results
  (untrusted text would re-enter in the model's voice), and never decide who may hear an
  answer from the conversation: that is read from the `actions` ledger. Anything new that
  enters a model call (a tool description, a prompt section, history) needs a bound.
- **Secrets are one file per process** under `deploy/.secrets/`. When a process needs a new
  secret, add it to that process's file in `bootstrap.py` and its `env_file` in the compose
  overlay. Never give the worker `surface.env`, `actions.env` or a connector's file.
- **Secrets** live in `.env` and `deploy/.secrets/`, both git-ignored. Never print, log or
  commit them. Never put real names of people or customers from outside this repo into it.

## Asking before acting

Ask the user before: pushing, force-pushing or rewriting history; deleting data volumes
(`docker compose down -v`); adding a service to the stack; changing a decision recorded in
`docs/decisions/`; spending on real model calls beyond a quick check.
