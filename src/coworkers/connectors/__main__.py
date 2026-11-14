"""Run one connector: ``python -m coworkers.connectors tickets``.

Each connector is its own process with only its own credential, so a compromise of one
does not expose the others.
"""

from __future__ import annotations

import os
import sys

import uvicorn

from coworkers import telemetry
from coworkers.config import get_settings
from coworkers.connectors import code, tickets, wiki
from coworkers.connectors.base import Connector, jwks_verifier


def build(source: str) -> Connector:
    issuer = os.environ["STS_ISSUER"]
    audience = os.environ["CONNECTOR_AUDIENCE"]
    connector = Connector(
        source,
        issuer=issuer,
        audience=audience,
        verifier=jwks_verifier(os.environ["STS_JWKS_URL"], issuer=issuer, audience=audience),
    )
    public = os.environ.get("PUBLIC_URL")
    settings = get_settings()  # the credential may come from the environment or SECRETS_DIR
    if source == "tickets":
        backend = tickets.Redmine(
            os.environ["REDMINE_URL"], settings.secret("redmine_api_key"), public_url=public
        )
        return tickets.build(connector, backend)
    if source == "code":
        return code.build(
            connector,
            code.Gitea(os.environ["GITEA_URL"], settings.secret("gitea_token"), public_url=public),
        )
    if source == "wiki":
        backend = wiki.BookStack(
            os.environ["BOOKSTACK_URL"], settings.secret("bookstack_token"), public_url=public
        )
        return wiki.build(connector, backend)
    raise SystemExit(f"unknown connector {source!r}; expected tickets, code or wiki")


if __name__ == "__main__":
    telemetry.setup(f"connector-{sys.argv[1]}")
    port = int(os.environ.get("PORT", "9000"))
    uvicorn.run(build(sys.argv[1]).app(), host="0.0.0.0", port=port)  # noqa: S104
