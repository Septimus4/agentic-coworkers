"""Connectors over real HTTP against the seeded Foo stack, with real delegation tokens.

These are the contract tests of the plan: a user sees what they may see, another user is
refused, and a token for a different connector, action or payload is rejected. They skip
when the stack or the bootstrap credentials are absent.
"""

import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx
import httpx2
import pytest
import uvicorn
from joserfc.jwk import ECKey
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from coworkers.config import get_settings
from coworkers.connectors import code, tickets, wiki
from coworkers.connectors.base import Connector
from coworkers.sts import TokenIssuer, TokenVerifier

ISSUER = "http://sts.test"
ENGINEER = "lee.kowalski"  # member of Engineering only


def _secrets() -> dict[str, str]:
    settings = get_settings()
    env = {
        "REDMINE_API_KEY": settings.redmine_api_key.get_secret_value(),
        "GITEA_TOKEN": settings.gitea_token.get_secret_value(),
        "BOOKSTACK_TOKEN": settings.bookstack_token.get_secret_value(),
    }
    if not all(env.values()):
        pytest.skip("run `python -m coworkers.bootstrap` first")
    return env


@pytest.fixture(scope="module")
def issuer() -> TokenIssuer:
    return TokenIssuer(ECKey.generate_key("P-256", parameters={"kid": "test"}), ISSUER)


@pytest.fixture(scope="module")
def urls(issuer: TokenIssuer) -> Iterator[dict[str, str]]:
    """Start the three connectors on free local ports."""
    settings, env = get_settings(), _secrets()
    try:
        httpx.get(f"{settings.redmine_url}/login", timeout=3)
    except httpx.HTTPError:
        pytest.skip("Foo stack is not running")
    servers, out = [], {}
    for source in ("tickets", "code", "wiki"):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        audience = f"http://127.0.0.1:{port}/mcp"
        verifier = TokenVerifier(issuer.jwks(), issuer=ISSUER, audience=audience)
        connector = Connector(
            source, issuer=ISSUER, audience=audience, verifier=lambda v=verifier: v
        )
        if source == "tickets":
            tickets.build(connector, tickets.Redmine(settings.redmine_url, env["REDMINE_API_KEY"]))
        elif source == "code":
            code.build(connector, code.Gitea(settings.gitea_url, env["GITEA_TOKEN"]))
        else:
            wiki.build(connector, wiki.BookStack(settings.bookstack_url, env["BOOKSTACK_TOKEN"]))
        server = uvicorn.Server(uvicorn.Config(connector.app(), port=port, log_level="error"))
        threading.Thread(target=server.run, daemon=True).start()
        servers.append(server)
        out[source] = audience
    time.sleep(1.5)
    yield out
    for server in servers:
        server.should_exit = True


async def call(
    issuer: TokenIssuer,
    audience: str,
    action: str,
    arguments: dict[str, Any],
    *,
    user: str = ENGINEER,
    token_audience: str | None = None,
    token_action: str | None = None,
    token_arguments: dict[str, Any] | None = None,
) -> Any:
    token = issuer.mint(
        subject=user,
        actors=["agent:eng-oncall"],
        audience=token_audience or audience,
        scope=token_action or action,
        arguments=token_arguments if token_arguments is not None else arguments,
        run_id="run-1",
        decision_id="dec-1",
    )
    async with (
        httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http,
        Client(streamable_http_client(audience, http_client=http)) as client,
    ):
        return await client.call_tool(action.split(".", 1)[1], arguments)


def text(result: Any) -> str:
    return " ".join(c.text for c in result.content if hasattr(c, "text"))


async def test_ownership_comes_from_codeowners(issuer: TokenIssuer, urls: dict[str, str]) -> None:
    result = await call(issuer, urls["code"], "code.owners", {"service": "billing"})
    assert not result.is_error
    assert "team-eng-billing" in text(result)
    assert "updated_at" in text(result)


async def test_person_without_a_gitea_account_gets_no_access(
    issuer: TokenIssuer, urls: dict[str, str]
) -> None:
    result = await call(
        issuer, urls["code"], "code.owners", {"service": "billing"}, user="no.such.person"
    )
    assert result.is_error


async def test_engineer_reads_engineering_tickets_but_not_people_ops(
    issuer: TokenIssuer, urls: dict[str, str]
) -> None:
    allowed = await call(
        issuer, urls["tickets"], "tickets.search", {"query": "a", "project": "eng"}
    )
    refused = await call(
        issuer, urls["tickets"], "tickets.search", {"query": "a", "project": "people"}
    )
    assert not allowed.is_error
    assert refused.is_error


async def test_wiki_service_account_never_returns_the_confidential_book(
    issuer: TokenIssuer, urls: dict[str, str]
) -> None:
    result = await call(issuer, urls["wiki"], "wiki.search", {"query": "Employee Relations Case"})
    assert not result.is_error
    assert "Employee Relations Case Procedure" not in text(result)
    catalog = await call(issuer, urls["wiki"], "wiki.search", {"query": "Service Catalog"})
    assert "Service Catalog" in text(catalog)


async def test_token_for_another_connector_is_refused(
    issuer: TokenIssuer, urls: dict[str, str]
) -> None:
    with pytest.raises(BaseException):  # noqa: B017, PT011 - the HTTP layer answers 401
        await call(
            issuer,
            urls["code"],
            "code.owners",
            {"service": "billing"},
            token_audience=urls["tickets"],
        )


async def test_token_for_another_action_is_refused(
    issuer: TokenIssuer, urls: dict[str, str]
) -> None:
    result = await call(
        issuer,
        urls["tickets"],
        "tickets.create",
        {"project": "eng", "subject": "x", "description": "y"},
        token_action="tickets.search",
    )
    assert result.is_error


async def test_swapped_arguments_are_refused(issuer: TokenIssuer, urls: dict[str, str]) -> None:
    approved = {"project": "eng", "subject": "Postmortem", "description": "as approved"}
    result = await call(
        issuer,
        urls["tickets"],
        "tickets.create",
        {**approved, "project": "security"},
        token_arguments=approved,
    )
    assert result.is_error
