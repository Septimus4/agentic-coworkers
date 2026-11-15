# Integration API

For programs that want to ask one of Foo's agents: a script, a CLI, an IDE assistant, another
service. Everything a program does here is done **as a signed-in person**, with that person's
access and nothing more.

- Base address: `http://localhost:8000/api/v1` in this setup
- Machine-readable description (OpenAPI 3.1): [`/api/v1/openapi.json`](openapi.json), also
  committed as `docs/openapi.json`
- Three operations: list agents, ask one, read the run

## What to expect

- **The agent works as the person the token belongs to.** It reads what they can read. The
  answer is returned to them and to nobody else.
- **Asking is asynchronous.** You start a run and poll it. Most runs finish in 5 to 15 seconds.
- **This API cannot approve anything.** When an agent wants to create or change something, the
  run waits and tells you where the person decides: the console, or chat. A program must not
  agree on a person's behalf.
- Other people's runs do not exist here: you get `404`, not `403`.

## Sign in

Calls carry an access token from Foo's identity provider, issued for this API:

```
Authorization: Bearer <access token>
```

The client is `coworkers-cli`, a public client (no secret). Two standard ways to get a token:

| Flow | For | How |
|---|---|---|
| Device flow, with PKCE | Scripts, CLIs, anything without a browser of its own | Show the person an address; they sign in there |
| Authorization code with PKCE | Tools that can open a browser and listen on a loopback address | Redirect to `http://127.0.0.1:8765/callback` |

For trying things out, the repository has the device flow as a script:

```sh
TOKEN=$(uv run python scripts/api_token.py)
```

It prints an address; sign in there (for example as `lee.kowalski`), and the token lands in
`TOKEN`. Tokens last five minutes. A token for another service, an ID token, or an expired
one gets `401`.

## Ask an agent

List who can be asked:

```sh
curl -s -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/agents
```

```json
[
  {"id": "eng-oncall", "name": "Eng On-call",
   "description": "Finds who owns a service, its runbook and related tickets. Flags stale docs.",
   "team": "team-eng-sre-core"}
]
```

Ask:

```sh
curl -s -X POST http://localhost:8000/api/v1/agents/eng-oncall/runs \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: 6f1c2f0e" \
  -d '{"question": "who owns billing?"}'
```

`202 Accepted`:

```json
{"id": "8d99f911-18e5-4662-819e-6f47a97fba9e", "agent": "eng-oncall", "status": "working",
 "answer": null, "approvals": [], "created_at": "2026-11-14T15:20:11Z", "finished_at": null,
 "url": "http://localhost:8000/runs/8d99f911-18e5-4662-819e-6f47a97fba9e"}
```

`Idempotency-Key` is optional. Sending the same key again returns the same run instead of
starting a second one, so a retry after a timeout is safe.

Read the run until `status` is no longer `working`:

```sh
curl -s -H "Authorization: Bearer $TOKEN" \
  http://localhost:8000/api/v1/runs/8d99f911-18e5-4662-819e-6f47a97fba9e
```

```json
{"id": "8d99f911-…", "agent": "eng-oncall", "status": "done",
 "answer": "Billing is owned by `@foo/team-eng-billing`.\n\nSources:\n- [foo/billing CODEOWNERS](…) — last updated 2026-05-04",
 "approvals": [], "created_at": "…", "finished_at": "…", "url": "…"}
```

## Run status

| `status` | Meaning | What to do |
|---|---|---|
| `working` | Queued, running, or consulting another agent | Poll again; once a second is fine |
| `waiting_for_approval` | The agent wants to change something | Show the person `approvals[].action` and `arguments`, and send them to `decide_at`. Keep polling: the run continues once they decide |
| `done` | `answer` is set | |
| `failed` | The run could not finish | Open `url` to see why |

`url` is the run in the console, where the person sees its sources, each action and decision,
and its trace.

## Errors

| Code | When |
|---|---|
| `401` | No token, or one that is expired or not issued for this API |
| `404` | No such agent or it is not live; no such run or it is someone else's |
| `422` | The body is not valid: `question` is required, at most 4,000 characters |
| `429` | This person started too many runs in the last minute, in chat and here together. Wait for `Retry-After` |

## A complete example

```python
import time, httpx

api = httpx.Client(
    base_url="http://localhost:8000/api/v1", headers={"Authorization": f"Bearer {token}"}
)
run = api.post("/agents/eng-oncall/runs", json={"question": "who owns billing?"}).json()
while run["status"] == "working":
    time.sleep(1)
    run = api.get(f"/runs/{run['id']}").json()
if run["status"] == "waiting_for_approval":
    print("Decide at", run["approvals"][0]["decide_at"])
else:
    print(run["answer"])
```

## Limits of this version

No streaming, no webhooks, and no way to start a skill by name. A person may start
`RUNS_PER_PERSON_PER_MINUTE` runs a minute, in chat and here together; more get `429`. The API is not
an MCP server; that is the natural next step for IDE assistants and is not built.
