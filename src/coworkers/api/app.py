"""Control plane: the token service, the button callback from chat, the web console, and
the integration API (mounted from ``v1``)."""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from coworkers import approvals, audience, skills, telemetry
from coworkers.api import v1
from coworkers.config import get_settings
from coworkers.console import actions, auth, views
from coworkers.mesh import Delegated, Found
from coworkers.policy import PolicyEngine
from coworkers.store.db import apply_schema, open_pool
from coworkers.sts import Denied, Granted, NeedsApproval, TokenIssuer, TokenService


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    settings.secret("service_secret")  # fail at start, not on the first token request
    pool = await open_pool(settings.secret("database_url"))
    await apply_schema(pool)
    issuer = TokenIssuer.from_file(settings.sts_key_file, settings.sts_issuer)
    app.state.issuer = issuer
    app.state.pool = pool
    app.state.engine = PolicyEngine.from_dir(settings.policy_dir)
    app.state.tokens = TokenService(pool, app.state.engine, issuer)
    v1.app.state.pool = pool
    v1.app.state.tokens = v1.AccessTokens.from_settings(settings)
    yield
    await pool.dispose()


telemetry.setup("api")
app = FastAPI(
    title="Coworkers control plane",
    lifespan=lifespan,
    # These routes are for the platform's own processes and for browsers. The API meant for
    # other programs is `v1`, which publishes its own description.
    openapi_url=None,
    # FastAPI's own tracing, limited to requests that belong to a run and kept free of content.
    telemetry={"exclude": telemetry.untraced, "logs": False, "operation_spans": False},
)


# The cookie carries only a session id and the sign-in handshake; identity lives in the
# database. Over plain HTTP on localhost here; set COOKIE_SECURE=true behind TLS.
app.add_middleware(
    SessionMiddleware,
    secret_key=get_settings().secret("session_secret"),
    session_cookie=auth.COOKIE,
    max_age=auth.SESSION_HOURS * 3600,
    same_site="lax",
    https_only=get_settings().cookie_secure,
)
app.mount("/static", StaticFiles(directory=views.STATIC), name="static")
app.mount("/api/v1", v1.app)
if get_settings().help_dir.is_dir():
    app.mount("/help", StaticFiles(directory=get_settings().help_dir, html=True), name="help")
app.include_router(auth.router)
app.include_router(views.router)
app.include_router(actions.router)


# The documentation site is static files generated from this repository, with no user data.
# Its generator relies on inline scripts, which the console's own policy forbids.
HELP_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; worker-src 'self' blob:; object-src 'none'; frame-ancestors 'none'"
)


@app.middleware("http")
async def harden(request: Request, call_next: Any) -> Response:
    response = await call_next(request)
    response.headers.update(auth.security_headers(get_settings()))
    if request.url.path.startswith("/help/"):
        response.headers["Content-Security-Policy"] = HELP_POLICY
    return response


@app.exception_handler(auth.NotSignedIn)
async def to_sign_in(request: Request, exc: auth.NotSignedIn) -> Response:
    target = f"/auth/login?next={request.url.path}"
    if request.headers.get("hx-request"):
        return Response(status_code=401, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


@app.exception_handler(auth.Forbidden)
async def forbidden(request: Request, exc: auth.Forbidden) -> Response:
    return await views.error(request, 403, "Not allowed", str(exc))


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
    title = {403: "Not allowed", 404: "Not found"}.get(exc.status_code, "Something went wrong")
    return await views.error(request, exc.status_code, title, str(exc.detail))


def service_caller(authorization: str = Header(default="")) -> None:
    """Only platform services may ask for tokens. A shared secret here; workload identity
    from the IdP in production (see docs/THREAT_MODEL.md)."""
    expected = f"Bearer {get_settings().secret('service_secret')}"
    if not hmac.compare_digest(authorization.encode(), expected.encode()):
        raise HTTPException(401, "invalid service credential")


_KINDS: dict[type, str] = {
    Granted: "granted",
    NeedsApproval: "needs_approval",
    Delegated: "delegated",
    Found: "found",
    Denied: "denied",
}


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
    kind = _KINDS[type(grant)]
    return {"kind": kind, **asdict(grant)}


@app.post("/mattermost/actions")
async def mattermost_action(body: dict[str, Any], request: Request) -> dict[str, Any]:
    """A click on a button under one of our messages, relayed by the Mattermost server.

    Mattermost does not sign these requests and keeps a button's context on the server, so
    the context's own signature proves the button was posted by our surface, and
    ``user_name`` says who clicked.
    """
    context = body.get("context") or {}
    secret, signature = get_settings().secret("action_secret"), str(context.get("sig", ""))
    pool = request.app.state.pool
    user_name, user_id = str(body.get("user_name", "")), str(body.get("user_id", ""))
    kind = context.get("kind", "approval")

    if kind == "skill":
        run_id, skill = str(context.get("run_id", "")), str(context.get("skill", ""))
        if not approvals.verify(secret, signature, "skill", run_id, skill):
            raise HTTPException(403, "invalid action")
        started = await skills.start_from_button(
            pool, parent_run_id=UUID(run_id), skill_id=skill, user_name=user_name, user_id=user_id
        )
        return {"ephemeral_text": started.message}

    if kind == "share":
        run_id = str(context.get("run_id", ""))
        if not approvals.verify(secret, signature, "share", run_id):
            raise HTTPException(403, "invalid action")
        shared = await audience.share(pool, UUID(run_id), user_name)
        return {"ephemeral_text": shared.message}

    approval_id, choice = str(context.get("approval_id", "")), str(context.get("choice", ""))
    if choice not in approvals.CHOICES or not approvals.verify(
        secret, signature, approval_id, choice
    ):
        raise HTTPException(403, "invalid action")
    outcome = await approvals.decide(pool, UUID(approval_id), choice, user_name)  # type: ignore[arg-type]
    if not outcome.accepted:
        return {"ephemeral_text": outcome.message}
    # Replace the card: the buttons go away and the decision stays on record in the thread.
    return {"update": {"message": outcome.message, "props": {"attachments": []}}}
