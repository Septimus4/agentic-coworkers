"""Integration API: other programs ask an agent, as a signed-in person.

The caller presents an access token from the corporate IdP. The run it starts is the kind a
chat message starts: it acts as that person, passes the same policy, and its answer is
returned to that person only. Approvals cannot be decided here: a program must not agree on a
person's behalf, so they wait in chat or in the console.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any, Literal, LiteralString
from uuid import UUID, uuid4

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet
from pydantic import BaseModel, Field

from coworkers import telemetry
from coworkers.config import Settings, get_settings
from coworkers.store import queue
from coworkers.store.db import Pool

KEYS_TTL_SECONDS = 300
ALGORITHMS = ["RS256", "ES256"]

Fetch = Callable[[str], Awaitable[Any]]


async def _get_json(url: str) -> Any:
    async with httpx.AsyncClient(timeout=5) as client:
        return (await client.get(url)).raise_for_status().json()


class AccessTokens:
    """Checks the IdP's access tokens: its signature, that it is current, and that it was
    issued for this API (an ID token or a token for another service is refused)."""

    def __init__(
        self, *, issuer: str, audience: str, metadata_url: str, fetch: Fetch = _get_json
    ) -> None:
        self._issuer, self._audience = issuer, audience
        self._metadata_url, self._fetch = metadata_url, fetch
        self._keys: KeySet | None = None
        self._fetched = 0.0

    @classmethod
    def from_settings(cls, settings: Settings) -> AccessTokens:
        base = settings.oidc_internal_url or settings.oidc_issuer
        return cls(
            issuer=settings.oidc_issuer,
            audience=settings.api_audience,
            metadata_url=f"{base}/.well-known/openid-configuration",
        )

    async def _keyset(self) -> KeySet:
        if self._keys is None or time.monotonic() - self._fetched > KEYS_TTL_SECONDS:
            metadata = await self._fetch(self._metadata_url)
            self._keys = KeySet.import_key_set(await self._fetch(metadata["jwks_uri"]))
            self._fetched = time.monotonic()
        return self._keys

    async def username(self, token: str) -> str:
        """The person the token was issued to. Raises ``ValueError`` if it is not acceptable."""
        try:
            claims = jwt.decode(token, await self._keyset(), algorithms=ALGORITHMS).claims
            jwt.JWTClaimsRegistry(
                iss={"essential": True, "value": self._issuer},
                aud={"essential": True, "value": self._audience},
                exp={"essential": True},
            ).validate(claims)
            return str(claims["preferred_username"])
        except (JoseError, KeyError, TypeError, httpx.HTTPError) as exc:
            raise ValueError(str(exc) or type(exc).__name__) from exc


class Agent(BaseModel):
    id: str = Field(description="How the agent is addressed, here and in chat.")
    name: str = Field(description="Its display name.")
    description: str = Field(description="What it is for, in one sentence, as its team wrote it.")
    team: str = Field(description="The team that owns the agent and answers for it.")


class Question(BaseModel):
    question: str = Field(
        min_length=1,
        max_length=4000,
        description="Asked as the person the token belongs to.",
        examples=["who owns billing?"],
    )


class PendingApproval(BaseModel):
    """Something the agent wants to change. Only the person decides, in the console or chat."""

    id: UUID = Field(description="The approval request.")
    action: str = Field(description="What the agent wants to do.", examples=["tickets.create"])
    arguments: dict[str, Any] = Field(description="Exactly what would be sent.")
    decide_at: str = Field(description="Console page where the person approves or declines.")


Status = Literal["working", "waiting_for_approval", "done", "failed"]
_STATUS: dict[str, Status] = {
    "queued": "working",
    "running": "working",
    "waiting_agent": "working",
    "waiting_approval": "waiting_for_approval",
    "done": "done",
    "failed": "failed",
}


class Run(BaseModel):
    id: UUID = Field(description="Use it to read the run again.")
    agent: str = Field(description="The agent asked.", examples=["eng-oncall"])
    status: Status = Field(
        description="`working` until it ends; `waiting_for_approval` while a change waits for "
        "the person; then `done` or `failed`."
    )
    answer: str | None = Field(description="Set once the status is `done`.")
    approvals: list[PendingApproval] = Field(
        description="Not empty while the status is `waiting_for_approval`."
    )
    created_at: datetime = Field(description="When the question was asked.")
    finished_at: datetime | None = Field(description="Set once the status is `done` or `failed`.")
    url: str = Field(description="The run in the console: sources, actions, decisions, trace.")


app = FastAPI(
    title="Agentic coworkers API",
    version="1.0.0",
    summary="Ask one of Foo's agents from another program, as a signed-in person.",
    description=(
        "A run started here acts as the person the access token belongs to: the agent reads "
        "what that person may read, and the answer is returned to that person only.\n\n"
        "Anything an agent wants to change waits for that person's approval in the console "
        "or in chat. This API cannot approve."
    ),
    # The app is mounted at /api/v1; without this a reader of the description, or a generated
    # client, would call /agents on the console's root.
    servers=[{"url": "/api/v1"}],
    responses={401: {"description": "No token, or one that is expired or not for this API."}},
    docs_url=None,
    redoc_url=None,
)
_bearer = HTTPBearer(
    description="An access token from Foo's identity provider, issued for this API."
)


async def caller(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials, Depends(_bearer)]
) -> str:
    try:
        return await request.app.state.tokens.username(credentials.credentials)
    except ValueError:
        raise HTTPException(
            401,
            "The access token is missing, expired or not for this API.",
            {"WWW-Authenticate": "Bearer"},
        ) from None


Caller = Annotated[str, Depends(caller)]


def _pool(request: Request) -> Pool:
    return request.app.state.pool


@app.get(
    "/agents",
    operation_id="list_agents",
    summary="List the agents that can be asked",
    description="Every live agent at Foo. Each answers as the person who asks it.",
)
async def agents(request: Request, user: Caller) -> list[Agent]:
    async with _pool(request).connection() as conn:
        cur = await conn.execute(
            "SELECT a.id, a.home_channel, v.manifest FROM agents a JOIN agent_versions v "
            "ON v.agent_id = a.id AND v.version = a.published_version "
            "WHERE a.status = 'published' ORDER BY a.id"
        )
        return [
            Agent(
                id=row["id"],
                name=row["manifest"].get("display_name") or row["id"],
                description=row["manifest"].get("description") or "",
                team=row["home_channel"],
            )
            for row in await cur.fetchall()
        ]


@app.post(
    "/agents/{agent_id}/runs",
    operation_id="ask_agent",
    status_code=202,
    summary="Ask an agent",
    responses={
        404: {"description": "No such agent, or it is not live."},
        429: {"description": "Too many questions from this person in the last minute."},
    },
)
async def ask(
    request: Request,
    user: Caller,
    agent_id: str,
    body: Question,
    idempotency_key: Annotated[
        str | None,
        Header(max_length=200, description="Repeat a request safely: the same key starts one run."),
    ] = None,
) -> Run:
    """Starts a run and returns at once. Poll the run until its status is `done` or `failed`."""
    pool = _pool(request)
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT published_version FROM agents WHERE id = %s AND status = 'published'",
            (agent_id,),
        )
        agent = await cur.fetchone()
    if agent is None:
        raise HTTPException(404, "No such agent, or it is not live.")
    if await queue.started_recently(pool, user) >= get_settings().runs_per_person_per_minute:
        raise HTTPException(429, "Too many questions in the last minute.", {"Retry-After": "60"})
    event_key = f"api:{user}:{idempotency_key or uuid4()}"
    with telemetry.tracer.start_as_current_span(
        "api.ask", attributes={"gen_ai.agent.name": agent_id, "coworkers.surface": "api"}
    ) as span:
        await queue.enqueue(
            pool,
            agent_id=agent_id,
            agent_version=agent["published_version"],
            event_key=event_key,
            principal=user,
            venue={"surface": "api", "restricted": False},
            input={"text": body.question.strip()},
            trace_context=telemetry.carrier(),
        )
        run = await _load(pool, "event_key = %s", event_key)
        span.set_attribute("coworkers.run.id", str(run.id))
    return run


@app.get(
    "/runs/{run_id}",
    operation_id="read_run",
    summary="Read a run: its status, and the answer once it is done",
    responses={404: {"description": "No such run, or it is someone else's."}},
)
async def run(request: Request, user: Caller, run_id: UUID) -> Run:
    return await _load(_pool(request), "id = %s AND principal = %s", run_id, user)


async def _load(pool: Pool, where: LiteralString, *params: Any) -> Run:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT r.id, r.agent_id, r.state, r.created_at, r.finished_at, "  # noqa: S608
            "(SELECT o.payload->>'text' FROM outbox o WHERE o.run_id = r.id AND o.kind = 'reply' "
            " ORDER BY o.id DESC LIMIT 1) AS answer "
            f"FROM runs r WHERE {where}",
            params,
        )
        row = await cur.fetchone()
        if row is None:
            raise HTTPException(404, "No such run, or it is someone else's.")
        cur = await conn.execute(
            "SELECT id, action, arguments FROM approvals WHERE run_id = %s AND decision IS NULL "
            "ORDER BY created_at",
            (row["id"],),
        )
        waiting = await cur.fetchall()
    console = get_settings().console_url
    return Run(
        id=row["id"],
        agent=row["agent_id"],
        status=_STATUS[row["state"]],
        answer=row["answer"] if row["state"] == "done" else None,
        approvals=[PendingApproval(**a, decide_at=f"{console}/waiting") for a in waiting],
        created_at=row["created_at"],
        finished_at=row["finished_at"],
        url=f"{console}/runs/{row['id']}",
    )


if __name__ == "__main__":  # python -m coworkers.api.v1 > docs/openapi.json
    import json

    print(json.dumps(app.openapi(), indent=2))
