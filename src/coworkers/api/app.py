"""Control plane API. Today: health and the token service. The console lands here too."""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel

from coworkers import approvals, telemetry
from coworkers.config import get_settings
from coworkers.policy import PolicyEngine
from coworkers.store.db import apply_schema, open_pool
from coworkers.sts import Granted, NeedsApproval, TokenIssuer, TokenService


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if not settings.service_secret:
        raise RuntimeError("SERVICE_SECRET is not set; run `python -m coworkers.bootstrap`")
    pool = await open_pool(settings.database_url)
    await apply_schema(pool)
    issuer = TokenIssuer.from_file(settings.sts_key_file, settings.sts_issuer)
    app.state.issuer = issuer
    app.state.pool = pool
    app.state.tokens = TokenService(pool, PolicyEngine.from_dir(settings.policy_dir), issuer)
    yield
    await pool.close()


telemetry.setup("api")
app = FastAPI(
    title="Coworkers control plane",
    lifespan=lifespan,
    # FastAPI's own tracing, limited to requests that belong to a run and kept free of content.
    telemetry={"exclude": telemetry.untraced, "logs": False, "operation_spans": False},
)


def service_caller(authorization: str = Header(default="")) -> None:
    """Only platform services may ask for tokens. A shared secret here; workload identity
    from the IdP in production (see docs/THREAT_MODEL.md)."""
    expected = f"Bearer {get_settings().service_secret}"
    if not hmac.compare_digest(authorization.encode(), expected.encode()):
        raise HTTPException(401, "invalid service credential")


class TokenRequest(BaseModel):
    run_id: UUID
    call_id: str
    action: str
    arguments: dict[str, Any]


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/sts/jwks.json")
async def jwks(request: Request) -> dict[str, Any]:
    return request.app.state.issuer.jwks()


@app.post("/sts/token", dependencies=[Depends(service_caller)])
async def token(body: TokenRequest, request: Request) -> dict[str, Any]:
    grant = await request.app.state.tokens.request(
        body.run_id, body.call_id, body.action, body.arguments
    )
    kind = (
        "granted"
        if isinstance(grant, Granted)
        else "needs_approval"
        if isinstance(grant, NeedsApproval)
        else "denied"
    )
    return {"kind": kind, **asdict(grant)}


@app.post("/mattermost/actions")
async def mattermost_action(body: dict[str, Any], request: Request) -> dict[str, Any]:
    """A click on an approval button, relayed by the Mattermost server.

    Mattermost does not sign these requests, so the button's own signature proves the card
    was posted by our surface, and ``user_name`` says who clicked.
    """
    context = body.get("context") or {}
    approval_id, choice = str(context.get("approval_id", "")), str(context.get("choice", ""))
    signature = str(context.get("sig", ""))
    secret = get_settings().action_secret
    if choice not in approvals.CHOICES or not approvals.verify(
        secret, approval_id, choice, signature
    ):
        raise HTTPException(403, "invalid action")
    outcome = await approvals.decide(
        request.app.state.pool,
        UUID(approval_id),
        choice,
        str(body.get("user_name", "")),  # type: ignore[arg-type]
    )
    if not outcome.accepted:
        return {"ephemeral_text": outcome.message}
    # Replace the card: the buttons go away and the decision stays on record in the thread.
    return {"update": {"message": outcome.message, "props": {"attachments": []}}}
