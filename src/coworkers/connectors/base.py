"""Shared plumbing for connectors.

A connector is an MCP server that is also an OAuth resource server: every request must
carry a delegation token issued for this connector. Each tool then checks that the token
covers exactly that action with exactly those arguments, and acts as the token's subject.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from opentelemetry import trace

from coworkers.sts import Claims, TokenError, TokenVerifier

JWKS_TTL_SECONDS = 300

VerifierFactory = Callable[[], TokenVerifier]


class NoAccess(Exception):
    """The person the agent acts for may not see or do this. Not an error of the platform."""


def jwks_verifier(jwks_url: str, *, issuer: str, audience: str) -> VerifierFactory:
    """Verifier backed by the token service's published keys, refreshed periodically."""
    cache: dict[str, Any] = {"at": 0.0, "verifier": None}

    def get() -> TokenVerifier:
        if cache["verifier"] is None or time.monotonic() - cache["at"] > JWKS_TTL_SECONDS:
            jwks = httpx.get(jwks_url, timeout=5).raise_for_status().json()
            cache["verifier"] = TokenVerifier(jwks, issuer=issuer, audience=audience)
            cache["at"] = time.monotonic()
        return cache["verifier"]

    return get


class _BearerVerifier:
    """Adapts our verifier to the MCP SDK's bearer middleware."""

    def __init__(self, verifier: VerifierFactory) -> None:
        self._verifier = verifier

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = self._verifier().verify(token)
        except (TokenError, httpx.HTTPError):
            return None
        return AccessToken(
            token=token,
            client_id=claims.agent,
            scopes=[claims.scope],
            expires_at=claims.expires_at,
            resource=claims.audience,
            subject=claims.subject,
        )


class Connector:
    """One source system exposed as MCP tools named ``<source>.<tool>``."""

    def __init__(self, source: str, *, issuer: str, audience: str, verifier: VerifierFactory):
        self.source = source
        self._audience = audience
        self._verifier = verifier
        self.server = MCPServer(
            source,
            token_verifier=_BearerVerifier(verifier),
            auth=AuthSettings(
                issuer_url=issuer,  # type: ignore[arg-type]
                resource_server_url=audience,  # type: ignore[arg-type]
                validate_token_resource=True,
            ),
        )

    def authorize(self, tool: str, arguments: Mapping[str, Any]) -> Claims:
        """Called first by every tool: is this call the one that was decided?"""
        token = get_access_token()
        if token is None:
            raise TokenError("no token")
        action = f"{self.source}.{tool}"
        claims = self._verifier().authorize(token.token, action=action, arguments=arguments)
        trace.get_current_span().set_attributes(
            {"coworkers.action": action, "coworkers.decision.id": claims.decision_id}
        )
        return claims

    def app(self) -> Any:
        # Accept requests only for the host this connector is addressed by.
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[urlsplit(self._audience).netloc, "127.0.0.1:*", "localhost:*"],
        )
        return self.server.streamable_http_app(
            json_response=True, stateless_http=True, transport_security=security
        )


Audience = Literal["everyone", "restricted"]


def item(
    *,
    title: str,
    url: str,
    updated_at: str | None,
    audience: Audience,
    text: str = "",
    **extra: Any,
) -> dict:
    """A result the agent can cite: where it is, when it last changed, and who may see it.

    ``audience`` is ``everyone`` only if every employee can open the item in the source
    system. Anything else is ``restricted``: the platform then keeps the answer between the
    agent and the person who asked, instead of posting it to a room.
    """
    return {
        "title": title,
        "url": url,
        "updated_at": updated_at,
        "audience": audience,
        "text": text,
        **extra,
    }
