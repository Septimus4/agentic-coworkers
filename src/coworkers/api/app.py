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
    app.state.tokens = TokenService(pool, PolicyEngine.from_dir(settings.policy_dir), issuer)
    yield
    await pool.close()


app = FastAPI(title="Coworkers control plane", lifespan=lifespan)


def service_caller(authorization: str = Header(default="")) -> None:
    """Only platform services may ask for tokens. Day 2: IdP client credentials instead."""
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
