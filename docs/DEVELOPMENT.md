# Developer guide

How to work on the platform: set it up, find your way around, and extend it. The rules that
every change must respect (the ten invariants, commit style, what to ask before doing) are in
[AGENTS.md](../AGENTS.md). Read that first; this page does not repeat it.

## Set up

You need Docker with Compose, [uv](https://docs.astral.sh/uv/) and about 5 GB of free memory.

```sh
cp .env.example .env                              # model endpoint, key and model name
docker compose -p takehome up -d --wait           # Foo's systems, from the seed
uv sync
uv run python -m coworkers.bootstrap              # once per fresh stack
scripts/compose.sh up -d keycloak otel
scripts/compose.sh up -d --wait api tickets code wiki-connector provisioner surface worker
```

`bootstrap` configures Foo's systems through their admin APIs, generates the platform's
secrets under `deploy/.secrets/` and writes the IdP realm. It is safe to run again.

No model key? Set `MODEL_DEFAULT=scripted` for a rule-based stand-in that needs no provider.

## The daily loop

```sh
uv run ruff format . && uv run ruff check .       # format and lint
uv run pyright                                    # types
uv run pytest -q                                  # tests (about 20 s)
uv run python scripts/smoke.py                    # end to end, through Mattermost and Keycloak
```

All four checks must pass before a commit; CI runs the same.

Two ways to run the platform while you work:

| | Start | After a code change | Logs |
|---|---|---|---|
| In containers (as CI does) | `scripts/compose.sh up -d …` | `scripts/compose.sh build api && scripts/compose.sh up -d` | `scripts/compose.sh logs -f worker` |
| On the host (faster to iterate) | `scripts/dev-up.sh` | `scripts/dev-down.sh && scripts/dev-up.sh` | `.run/*.log` |

Tests that need the database use their own, `coworkers_test`, on the platform Postgres
(port 5433), and skip when it is down. Nothing in the test suite calls a model provider.

## How a request flows through the code

```mermaid
sequenceDiagram
  participant S as surface/__main__.py
  participant Q as store/queue.py
  participant W as worker.py
  participant L as agent/loop.py
  participant G as agent/gateway.py
  participant T as sts/service.py
  participant C as connectors/*.py
  S->>Q: enqueue (after the venue check)
  W->>Q: claim
  W->>L: run_loop(model, gateway, messages, tools)
  L->>G: execute(tool call)
  G->>T: token for this action?
  T-->>G: token · needs approval · denied · delegated
  G->>C: MCP call with the token
  C-->>G: items, each with its audience
  L-->>W: done · suspended
  W->>Q: answer to the outbox, or park the run
  S->>Q: deliver from the outbox
```

| To understand | Read |
|---|---|
| How an action is decided | `policy/engine.py`, `policies/platform.cedar`, `sts/service.py` |
| What a token contains and how it is checked | `sts/tokens.py`, `connectors/base.py` |
| How a run pauses for a person and resumes | `agent/loop.py`, `approvals.py`, `store/queue.py` |
| Where an answer is delivered | `audience.py`, `surface/__main__.py` (`deliver`) |
| How one agent consults another | `mesh.py` |
| Who may do what in the console | `console/access.py` |
| The tables | `store/schema.sql` (applied on start, idempotent) |

[ARCHITECTURE.md](ARCHITECTURE.md) has the same in prose and diagrams.

## How to…

### Add a source (a new connected system)

A source is an MCP server that accepts only the platform's per-action tokens, plus a manifest.

1. **Write the connector** in `src/coworkers/connectors/<name>.py`. Follow `wiki.py`, the
   smallest one: a client class for the system, and a `build(connector, client)` function
   that registers the tools.

   ```python
   @tool(annotations=READ)
   async def search(query: str) -> list[dict]:
       """Search … (this docstring is what the model reads)."""
       connector.authorize("search", {"query": query})  # always the first line
       return await client.search(query)
   ```

   - `connector.authorize(tool, arguments)` checks the token's audience, action and argument
     hash, and returns the claims. `claims.subject` is the person to act as.
   - Return results through `item(...)`. `audience` is required: `"everyone"` only if every
     employee can open the item in that system, otherwise `"restricted"`. When unsure,
     restricted.
   - Raise `NoAccess` when the system refuses that person. Never fall back to a broader
     credential.
   - Keep results small: a search returns a few items with a short excerpt, a read returns
     one capped page. Put long text in one field (`text`) and keep ids, titles, links and
     dates short: when a run's conversation outgrows its context budget, long fields of
     older results are cleared and short ones stay (`agent/context.py`).
2. **Register it** in `connectors/__main__.py` and add a service in
   `deploy/compose.platform.yml` with its own secrets file (written by `bootstrap.py`).
3. **Add the manifest** `sources/<name>.yaml`:

   ```yaml
   id: wiki
   owner: team-it-saas-admin        # the team that grants access
   url: http://localhost:9103/mcp
   identity: service-account        # or as-user
   data_class: internal
   read_actions: [search, read]     # everything else counts as a write
   ```
4. **Load it**: `scripts/compose.sh run --rm sync` reads the manifests and the connector's
   tool list into the registry.
5. **Test it**: token checks with a fake backend (see `tests/test_tokens.py`), and behaviour
   against the real system in `tests/test_connectors.py`.

Reads are allowed and writes need the asker's approval by default, so a new source needs no
policy change unless one of its actions should be forbidden outright.

### Change what agents may do

Policies are Cedar files in `policies/`. `forbid` always wins over `permit`.

- Teams do not write Cedar. Their per-action choices in the console ("off", "without asking
  each time") are turned into policies about their own agent by `policy/team.py` and passed
  to the engine with each decision.
- A `forbid` in `platform.cedar` is a limit no team can lift. Give each policy one `@id`; the
  id is what the audit log and the console show.
- Every fact a policy uses comes from `sts/service.py`, read from the platform's records. A
  new fact needs a safe default in `policy/engine.py` (the value that denies).
- Add a property test in `tests/test_policy.py` that would fail if the limit could be lifted,
  marked `@pytest.mark.safety(...)`, then regenerate the report:
  `uv run pytest -q -m safety --safety-report=docs/SAFETY.md`.

### Add an agent, or a template

- A seeded agent is a manifest in `agents/` (see `agents/eng-oncall.yaml`), loaded by `sync`.
- People create agents in the console from the templates in
  `console/agent_templates.yaml`. A template is a name, a summary, pre-selected sources,
  instructions, skills and checks.
- Give both `checks`: a question and what the record must show (`uses`, `asks` or `never` an
  action, or `private`). They gate publishing in the console; see `checks.py`. To add a kind
  of expectation, add a case to `checks.holds`, and keep it about the record, not the answer.

### Add a model provider

Anything that speaks the chat-completions format is configuration: `OPENAI_BASE_URL`,
`OPENAI_API_KEY`, `MODEL_DEFAULT`. For a different wire format, implement the `Model`
protocol in `model/base.py` (one method, `turn(messages, tools)`) next to `model/chat.py`,
and select it in `worker.models`. Test it with recorded responses, as `tests/test_model.py`
does; never against a live provider.

### Add a console page or action

- A handler takes `user: Viewer` to read and `user: Actor` to change something. `Actor` also
  checks the CSRF token.
- The rule for who may do it is a function in `console/access.py`, with a test in
  `tests/test_access.py`. Check it in the handler, not only in the template.
- Every change writes an audit event in the same transaction.
- No inline scripts: JavaScript goes in `console/static/`. Macros come from `_macros.html`.

### Call the platform from another program

The integration API under `/api/v1` lets a program ask an agent for a signed-in person. Its
OpenAPI description is served at `/api/v1/openapi.json`; see [API.md](API.md).

### Prove a security property

Write a test that fails if the property breaks, and mark it:

```python
@pytest.mark.safety("TOK-03", "A token is used with other arguments", "The connector recomputes the hash")
```

For anything involving the model, use `ScriptedModel` and assume the model does what the
attacker wants: see `tests/test_redteam.py`.

## Debugging

- **One request, end to end**: open the run in the console and press **Open trace**, or go
  to Grafana (http://localhost:3001) → Explore → Tempo. Spans carry ids, action names and
  decisions, never content.
- **Why was an action refused?** The run page lists each decision with the policy ids. The
  same is in `audit_events`.
- **Everything is suddenly forbidden**: a caller is not passing a fact the policy needs, and
  the safe default denies. Check the context built in `sts/service.py`.
- **The bot does not answer**: `scripts/compose.sh logs surface worker`. A suspended agent
  stops listening; a new agent needs the `provisioner` to be running.
- **Console sign-in fails**: Keycloak imports its realm only when the container is created.
  After changing the realm in `bootstrap.py`, rerun bootstrap and recreate `keycloak`.

More pitfalls, with their causes, are under "Things that will bite you" in
[AGENTS.md](../AGENTS.md).

## The documentation site

The Markdown files in `docs/` are also a site, built with Docusaurus from `website/` and
served by the API at `/help` (the console links to it). The image build runs it, and a broken
link between pages fails the build.

```sh
cd website && npm install && npm start -- --port 3002   # preview on http://localhost:3002/help/
                                                        # (3000 is Foo's Gitea)
```

Write for both: plain Markdown that reads well on GitHub. Mermaid for diagrams, no MDX, and
add a new page to `website/sidebars.js`. Links to files outside `docs/` are turned into links
to the repository.

## Where the documentation lives

| Document | Change it when |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | Behaviour, a process boundary, a table or a flow changes (same commit) |
| [decisions/](decisions/) | A design choice with a real alternative is made |
| [THREAT_MODEL.md](THREAT_MODEL.md) | A process, credential or trust boundary is added; a residual risk is closed or opened |
| [SAFETY.md](SAFETY.md) | Never by hand: it is generated from the tests |
| [USER_GUIDE.md](USER_GUIDE.md) | Anything a person sees in chat or the console changes |
| [OPERATIONS.md](OPERATIONS.md) | A setting, a process or a way to run it changes |
| [API.md](API.md) | The integration API changes |
