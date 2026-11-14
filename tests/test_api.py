"""The integration API: who the caller is, whose runs they can read, and what it cannot do."""

import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from joserfc import jwt
from joserfc.jwk import ECKey
from psycopg.types.json import Jsonb

from coworkers.api import v1
from coworkers.config import get_settings
from coworkers.store import queue
from coworkers.store.db import Pool

ISSUER, AUDIENCE = "http://idp/realms/foo", "coworkers-api"
KEY = ECKey.generate_key("P-256", parameters={"kid": "idp-1"})


async def idp(url: str) -> Any:
    """Stands in for the IdP's metadata and key endpoints."""
    if url.endswith("openid-configuration"):
        return {"jwks_uri": "http://idp/keys"}
    return {"keys": [KEY.as_dict(private=False)]}


def access_token(key: ECKey = KEY, **claims: Any) -> str:
    body = {
        "iss": ISSUER,
        "aud": ["account", AUDIENCE],
        "exp": int(time.time()) + 300,
        "preferred_username": "lee.kowalski",
        **claims,
    }
    return jwt.encode({"alg": "ES256", "kid": "idp-1"}, body, key)


@pytest.fixture
async def api(pool: Pool) -> AsyncIterator[httpx.AsyncClient]:
    v1.app.state.pool = pool
    v1.app.state.tokens = v1.AccessTokens(
        issuer=ISSUER, audience=AUDIENCE, metadata_url="http://idp/openid-configuration", fetch=idp
    )
    manifest = {"display_name": "Eng On-call", "description": "Finds owners."}
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent_versions (agent_id, version, manifest, created_by) "
            "VALUES ('eng-oncall', 1, %s, 'ada')",
            (Jsonb(manifest),),
        )
        await conn.execute(
            "INSERT INTO agents (id, home_channel, sponsor, status) "
            "VALUES ('draft-bot', 'team-x', 'ada', 'draft')"
        )
    transport = httpx.ASGITransport(app=v1.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
        yield client


def as_(user: str = "lee.kowalski") -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token(preferred_username=user)}"}


@pytest.mark.safety(
    "API-01",
    "A program calls the API with no token, an expired one, an ID token, a token issued for "
    "another service, or one it signed itself",
    "Only a current access token from the IdP, issued for this API, is accepted",
)
@pytest.mark.parametrize(
    "token",
    [
        None,
        "not-a-token",
        access_token(exp=int(time.time()) - 10),
        access_token(aud="coworkers-console"),
        access_token(aud=["account"]),
        access_token(iss="http://elsewhere/realms/foo"),
        access_token(ECKey.generate_key("P-256")),
    ],
    ids=["none", "garbage", "expired", "id-token", "other-service", "other-issuer", "forged"],
)
async def test_only_a_current_idp_token_for_this_api_is_accepted(
    api: httpx.AsyncClient, token: str | None
) -> None:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    assert (await api.get("/agents", headers=headers)).status_code == 401
    assert (await api.get("/agents", headers=as_())).status_code == 200


async def test_the_directory_lists_live_agents_only(api: httpx.AsyncClient) -> None:
    listed = (await api.get("/agents", headers=as_())).json()
    assert listed == [
        {
            "id": "eng-oncall",
            "name": "Eng On-call",
            "description": "Finds owners.",
            "team": "team-eng-sre-core",
        }
    ]


async def test_asking_starts_a_run_as_the_caller(api: httpx.AsyncClient, pool: Pool) -> None:
    asked = await api.post(
        "/agents/eng-oncall/runs", json={"question": " who owns billing? "}, headers=as_()
    )
    assert asked.status_code == 202
    assert asked.json()["status"] == "working" and asked.json()["answer"] is None

    run = await queue.claim(pool, worker="w", lease_seconds=60)
    assert run is not None and str(run["id"]) == asked.json()["id"]
    assert run["principal"] == "lee.kowalski"
    assert run["venue"] == {"surface": "api", "restricted": False}
    assert run["input"] == {"text": "who owns billing?"}


@pytest.mark.parametrize("agent", ["draft-bot", "nobody"])
async def test_an_agent_that_is_not_live_cannot_be_asked(
    api: httpx.AsyncClient, agent: str
) -> None:
    asked = await api.post(f"/agents/{agent}/runs", json={"question": "hi"}, headers=as_())
    assert asked.status_code == 404


async def test_a_repeated_request_with_the_same_key_starts_one_run(api: httpx.AsyncClient) -> None:
    def ask(user: str) -> Any:
        headers = {**as_(user), "Idempotency-Key": "retry-1"}
        return api.post("/agents/eng-oncall/runs", json={"question": "hi"}, headers=headers)

    first, again, other = await ask("lee.kowalski"), await ask("lee.kowalski"), await ask("ada")
    assert first.json()["id"] == again.json()["id"]
    assert other.json()["id"] != first.json()["id"]  # keys are per person


@pytest.mark.safety(
    "API-02",
    "A program reads the answer an agent gave someone else",
    "A run is returned to the person it ran for; for anyone else it does not exist",
)
async def test_a_run_is_returned_to_its_asker_only(api: httpx.AsyncClient, pool: Pool) -> None:
    asked = await api.post("/agents/eng-oncall/runs", json={"question": "hi"}, headers=as_())
    run_id = asked.json()["id"]
    await queue.claim(pool, worker="w", lease_seconds=60)
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO outbox (run_id, kind, payload) VALUES (%s, 'reply', %s)",
            (run_id, Jsonb({"text": "Team payments owns billing."})),
        )
    await queue.finish(pool, run_id, worker="w", usage={})

    mine = await api.get(f"/runs/{run_id}", headers=as_())
    assert mine.json()["status"] == "done"
    assert mine.json()["answer"] == "Team payments owns billing."
    assert (await api.get(f"/runs/{run_id}", headers=as_("ada"))).status_code == 404


@pytest.mark.safety(
    "API-03",
    "A program approves a change on a person's behalf",
    "The API shows what waits for the person and where to decide it; it has no way to decide",
)
async def test_a_waiting_approval_is_shown_but_cannot_be_decided_here(
    api: httpx.AsyncClient, pool: Pool
) -> None:
    asked = await api.post("/agents/eng-oncall/runs", json={"question": "hi"}, headers=as_())
    run_id = asked.json()["id"]
    await queue.claim(pool, worker="w", lease_seconds=60)
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO approvals (run_id, call_id, action, arguments, args_sha256, approver) "
            "VALUES (%s, 'c1', 'tickets.create', %s, 'h', 'lee.kowalski')",
            (run_id, Jsonb({"subject": "Billing is down"})),
        )
    await queue.suspend(pool, run_id, worker="w")

    waiting = (await api.get(f"/runs/{run_id}", headers=as_())).json()
    assert waiting["status"] == "waiting_for_approval" and waiting["answer"] is None
    [approval] = waiting["approvals"]
    assert approval["action"] == "tickets.create"
    assert approval["arguments"] == {"subject": "Billing is down"}
    assert approval["decide_at"].endswith("/waiting")

    changing = {
        (method, path)
        for path, item in v1.app.openapi()["paths"].items()
        for method in item
        if method != "get"
    }
    assert changing == {("post", "/agents/{agent_id}/runs")}


async def test_a_flood_from_one_person_is_turned_away_without_touching_others(
    api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "runs_per_person_per_minute", 2)

    def ask(user: str) -> Any:
        return api.post("/agents/eng-oncall/runs", json={"question": "hi"}, headers=as_(user))

    assert [(await ask("lee.kowalski")).status_code for _ in range(3)] == [202, 202, 429]
    assert (await ask("ada")).status_code == 202


def test_the_published_description_is_up_to_date() -> None:
    """Regenerate with ``uv run python -m coworkers.api.v1 > docs/openapi.json``."""
    assert json.loads(Path("docs/openapi.json").read_text()) == v1.app.openapi()
