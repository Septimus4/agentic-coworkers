"""Sign-in through the corporate IdP, and the console session.

OpenID Connect authorization code flow with PKCE; the console is a confidential client. The
IdP owns passwords, MFA and session policy. The platform keeps a short server-side session:
the browser cookie holds a random id, the table holds who it is and their IdP groups.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta
from functools import lru_cache
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import delete, func, select

from coworkers.config import Settings, get_settings
from coworkers.console.access import User
from coworkers.store import audit
from coworkers.store.db import fetch_one
from coworkers.store.tables import console_sessions

SESSION_HOURS = 8
COOKIE = "coworkers_session"

router = APIRouter(prefix="/auth")


class NotSignedIn(Exception):
    """No valid session: send the browser to the IdP."""


class Forbidden(Exception):
    """Signed in, but not allowed to do this."""


@lru_cache
def _idp() -> Any:
    settings = get_settings()
    oauth = OAuth()
    # Metadata is fetched over the internal address; it still names the public issuer and
    # the public authorization endpoint, which is what the browser and the ID token use.
    base = settings.oidc_internal_url or settings.oidc_issuer
    oauth.register(
        "idp",
        client_id=settings.oidc_client_id,
        client_secret=settings.secret("oidc_client_secret"),
        server_metadata_url=f"{base}/.well-known/openid-configuration",
        client_kwargs={"scope": "openid profile email", "code_challenge_method": "S256"},
    )
    return oauth.idp


def security_headers(settings: Settings) -> dict[str, str]:
    """Sent with every response. Scripts and styles only from the console itself; no framing.

    Forms may post to the console and, for sign-out, be redirected to the IdP.
    """
    idp = urlsplit(settings.oidc_issuer)
    return {
        "Content-Security-Policy": (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; "
            f"base-uri 'none'; frame-ancestors 'none'; form-action 'self' {idp.scheme}://{idp.netloc}"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
    }


def _hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode()).hexdigest()


def _safe_next(target: str | None) -> str:
    """Only ever redirect back into the console."""
    return target if target and target.startswith("/") and not target.startswith("//") else "/"


@router.get("/login")
async def login(request: Request, next: str | None = None) -> Response:
    request.session["next"] = _safe_next(next)
    callback = f"{get_settings().console_url}/auth/callback"
    return await _idp().authorize_redirect(request, callback)


@router.get("/callback")
async def callback(request: Request) -> Response:
    try:
        # Checks state, exchanges the code with the PKCE verifier, and validates the ID
        # token's signature, issuer, audience, expiry and nonce.
        token = await _idp().authorize_access_token(request)
    except OAuthError as exc:
        return Response(f"Sign-in failed: {exc.error}", status_code=400)
    claims = token["userinfo"]
    username = claims["preferred_username"]
    session_id = secrets.token_urlsafe(32)
    async with request.app.state.pool.begin() as conn:
        await conn.execute(
            delete(console_sessions).where(console_sessions.c.expires_at < func.now())
        )
        await conn.execute(
            console_sessions.insert().values(
                id_hash=_hash(session_id),
                username=username,
                name=claims.get("name") or username,
                groups=list(claims.get("groups", [])),
                id_token=token["id_token"],
                csrf=secrets.token_urlsafe(24),
                expires_at=func.now() + timedelta(hours=SESSION_HOURS),
            )
        )
        await audit.append(conn, "console.signed-in", principal=username, detail={})
    target = request.session.pop("next", "/")
    request.session.clear()
    request.session["sid"] = session_id
    return RedirectResponse(_safe_next(target), status_code=303)


async def _session(request: Request) -> dict[str, Any] | None:
    session_id = request.session.get("sid")
    if not session_id:
        return None
    live = select(console_sessions).where(
        console_sessions.c.id_hash == _hash(session_id), console_sessions.c.expires_at > func.now()
    )
    async with request.app.state.pool.begin() as conn:
        return await fetch_one(conn, live)


def _user(row: dict[str, Any], settings: Settings) -> User:
    return User.from_groups(
        row["username"],
        row["name"],
        row["groups"],
        admin_group=settings.admin_group,
        auditor_groups=settings.auditor_groups,
        csrf=row["csrf"],
    )


async def current_user(request: Request) -> User:
    row = await _session(request)
    if row is None:
        raise NotSignedIn
    return _user(row, get_settings())


Viewer = Annotated[User, Depends(current_user)]


async def acting_user(request: Request, user: Viewer) -> User:
    """For anything that changes state: the request must carry the session's CSRF token."""
    sent = request.headers.get("x-csrf-token") or (await request.form()).get("csrf") or ""
    if not hmac.compare_digest(str(sent), user.csrf):
        raise Forbidden("This form has expired. Reload the page and try again.")
    return user


Actor = Annotated[User, Depends(acting_user)]


@router.post("/logout")
async def logout(request: Request, user: Actor) -> Response:
    row = await _session(request)
    async with request.app.state.pool.begin() as conn:
        await conn.execute(
            delete(console_sessions).where(console_sessions.c.username == user.username)
        )
    request.session.clear()
    # End the IdP session too, or the next visit would sign straight back in.
    metadata = await _idp().load_server_metadata()
    home = f"{get_settings().console_url}/auth/signed-out"
    query = urlencode(
        {"post_logout_redirect_uri": home, "id_token_hint": row["id_token"] if row else ""}
    )
    return RedirectResponse(f"{metadata['end_session_endpoint']}?{query}", status_code=303)


@router.get("/signed-out")
async def signed_out() -> Response:
    return Response(
        '<!doctype html><meta charset="utf-8"><title>Signed out</title>'
        '<link rel="stylesheet" href="/static/console.css">'
        '<main class="narrow"><h1>Signed out</h1><p>You are signed out of the console and of '
        'Foo single sign-on.</p><p><a class="button" href="/auth/login">Sign in again</a></p>'
        "</main>",
        media_type="text/html",
    )
