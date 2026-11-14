"""One-off setup against a fresh Foo Corp stack: ``python -m coworkers.bootstrap``.

Idempotent. It changes nothing in Foo's files; it uses the admin APIs to

1. switch on the Mattermost settings bots and button callbacks need,
2. obtain the credentials each connector holds (written to ``deploy/.secrets``),
3. create a read-only wiki service account,
4. generate the Keycloak realm from Foo's own directory (people and teams), with one client
   for the console and one for the workers.

Shortcut, stated: BookStack has no API to create API tokens, so the two wiki tokens are
inserted into its database. In production an admin issues the token in the UI.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import subprocess
from pathlib import Path
from typing import Any

import httpx
from cryptography.fernet import Fernet

from coworkers.config import get_settings

ADMIN_PASSWORD = os.environ.get("FOO_ADMIN_PASSWORD", "Foo-Admin-2026!")
USER_PASSWORD = os.environ.get("FOO_USER_PASSWORD", "Foo-User-2026!")
COMPOSE = ["docker", "compose", "-p", os.environ.get("COMPOSE_PROJECT", "takehome")]
SECRETS = Path("deploy/.secrets")
REALM_FILE = Path("deploy/keycloak/foo-realm.json")
CALLBACK_HOSTS = "api surface host.docker.internal localhost"
WIKI_ROLE = "Coworkers Reader"
WIKI_USER = "svc-coworkers@foo.example"
WIKI_VIEW = [
    "access-api",
    "book-view-all",
    "chapter-view-all",
    "page-view-all",
    "bookshelf-view-all",
]


def main() -> None:
    settings = get_settings()
    SECRETS.mkdir(parents=True, exist_ok=True)
    SECRETS.chmod(0o700)

    mm = mattermost_admin(settings.mattermost_url)
    configure_mattermost(mm)
    # One file per process, so each container is given only what it needs.
    _write("mattermost-admin", MATTERMOST_ADMIN_TOKEN=mm.headers["Authorization"][7:])
    _write("tickets", REDMINE_API_KEY=redmine_key(settings.redmine_url))
    _write("code", GITEA_TOKEN=gitea_token(settings.gitea_url))
    _write("wiki", BOOKSTACK_TOKEN=wiki_service_token(settings.bookstack_url))
    # Generated once and kept: rotating these would orphan stored bot tokens and open cards.
    _write_once("service", SERVICE_SECRET=secrets.token_urlsafe(32))
    _write_once("surface", SECRET_KEY=Fernet.generate_key().decode())
    _write_once("actions", ACTION_SECRET=secrets.token_urlsafe(32))
    # Client secrets are baked into the realm file, so they are kept too.
    console = _write_once(
        "console",
        OIDC_CLIENT_SECRET=secrets.token_urlsafe(32),
        SESSION_SECRET=secrets.token_urlsafe(32),
    )
    write_realm(mm, settings.console_url, console["OIDC_CLIENT_SECRET"])


def _write(name: str, **values: str) -> None:
    path = SECRETS / f"{name}.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    path.chmod(0o600)
    print(f"wrote {path}")


def _write_once(name: str, **values: str) -> dict[str, str]:
    """Write the file if it is missing; return what it holds."""
    path = SECRETS / f"{name}.env"
    if not path.exists():
        _write(name, **values)
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


# --- Mattermost -----------------------------------------------------------------------------


def mattermost_admin(url: str) -> httpx.Client:
    client = httpx.Client(base_url=f"{url}/api/v4", timeout=30)
    login = client.post("/users/login", json={"login_id": "admin", "password": ADMIN_PASSWORD})
    login.raise_for_status()
    client.headers["Authorization"] = f"Bearer {login.headers['Token']}"
    return client


def configure_mattermost(mm: httpx.Client) -> None:
    patch = {
        "ServiceSettings": {
            "EnableBotAccountCreation": True,
            "EnableUserAccessTokens": True,
            "AllowedUntrustedInternalConnections": CALLBACK_HOSTS,
        }
    }
    mm.put("/config/patch", json=patch).raise_for_status()
    print("mattermost: bots, access tokens and callback hosts enabled")


# --- Connector credentials ------------------------------------------------------------------


def redmine_key(url: str) -> str:
    response = httpx.get(f"{url}/my/account.json", auth=("admin", ADMIN_PASSWORD), timeout=30)
    return response.raise_for_status().json()["user"]["api_key"]


def gitea_token(url: str) -> str:
    auth = ("foo-admin", ADMIN_PASSWORD)
    base = f"{url}/api/v1/users/foo-admin/tokens"
    httpx.delete(f"{base}/coworkers", auth=auth, timeout=30)  # rotate on every run
    response = httpx.post(
        base, auth=auth, json={"name": "coworkers", "scopes": ["all"]}, timeout=30
    )
    return response.raise_for_status().json()["sha1"]


def wiki_service_token(url: str) -> str:
    """Create the read-only service account and return ``token_id:secret`` for it."""
    admin_secret = secrets.token_urlsafe(24)
    _wiki_insert_token("coworkers-bootstrap", admin_secret, "email='admin@foo.example'")
    try:
        api = httpx.Client(
            base_url=f"{url}/api",
            headers={"Authorization": f"Token coworkers-bootstrap:{admin_secret}"},
            timeout=30,
        )
        roles = api.get("/roles", params={"count": 100}).raise_for_status().json()["data"]
        role = next((r for r in roles if r["display_name"] == WIKI_ROLE), None)
        body = {
            "display_name": WIKI_ROLE,
            "description": "Read-only account for agents",
            "permissions": WIKI_VIEW,
        }
        if role:
            api.put(f"/roles/{role['id']}", json=body).raise_for_status()
        else:
            role = api.post("/roles", json=body).raise_for_status().json()
        users = api.get("/users", params={"filter[email]": WIKI_USER}).raise_for_status().json()
        if not users["data"]:
            api.post(
                "/users",
                json={
                    "name": "Coworkers Service",
                    "email": WIKI_USER,
                    "roles": [role["id"]],
                    "password": secrets.token_urlsafe(24),
                },
            ).raise_for_status()
    finally:
        _wiki_sql("DELETE FROM api_tokens WHERE token_id='coworkers-bootstrap'")

    secret = secrets.token_urlsafe(24)
    _wiki_insert_token("coworkers", secret, f"email='{WIKI_USER}'")
    print("wiki: read-only service account ready")
    return f"coworkers:{secret}"


def _wiki_insert_token(token_id: str, secret: str, where: str) -> None:
    hashed = subprocess.run(  # noqa: S603
        [
            *COMPOSE,
            "exec",
            "-T",
            "wiki",
            "php",
            "-r",
            f'echo password_hash("{secret}", PASSWORD_BCRYPT);',
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    # All interpolated values are constants or generated in this module, never user input.
    _wiki_sql(f"DELETE FROM api_tokens WHERE token_id='{token_id}'")
    _wiki_sql(
        "INSERT INTO api_tokens (name, token_id, secret, user_id, expires_at, created_at, "
        f"updated_at) SELECT '{token_id}', '{token_id}', '{hashed}', id, '2099-01-01', now(), "
        f"now() FROM users WHERE {where}"
    )


def _wiki_sql(sql: str) -> None:
    subprocess.run(  # noqa: S603
        [
            *COMPOSE,
            "exec",
            "-T",
            "wiki-db",
            "mariadb",
            "-ubookstack",
            "-pbookstackpass",
            "bookstack",
            "-e",
            sql,
        ],
        capture_output=True,
        text=True,
        check=True,
    )


# --- Keycloak realm from Foo's directory ----------------------------------------------------


def write_realm(mm: httpx.Client, console_url: str, console_secret: str) -> None:
    """People from Mattermost; one group per team channel; channel admins become leads.

    The seed has no real channel admins (only the system admin, who created the channels),
    so no leads are produced here. Agent ownership therefore rests on team membership plus
    a second team member approving, not on a lead role.
    """
    users = _paged(mm, "/users", active="true")
    people = {
        u["id"]: u for u in users if not u.get("is_bot") and u["email"].endswith("@foo.example")
    }

    groups: dict[str, list[str]] = {u["username"]: [] for u in people.values()}
    team_names: list[str] = []
    for team in mm.get("/teams", params={"per_page": 200}).raise_for_status().json():
        for channel in _paged(mm, f"/teams/{team['id']}/channels") + _private(mm, team["id"]):
            if not channel["name"].startswith("team-"):
                continue
            team_names.append(channel["name"])
            for member in _paged(mm, f"/channels/{channel['id']}/members"):
                user = people.get(member["user_id"])
                if not user:
                    continue
                groups[user["username"]].append(f"/teams/{channel['name']}")
                # The system admin created every seeded channel; that is not team leadership.
                if member.get("scheme_admin") and "system_admin" not in user["roles"]:
                    groups[user["username"]].append(f"/teams/{channel['name']}/leads")

    def person(u: dict[str, Any]) -> dict[str, Any]:
        admin = "system_admin" in u["roles"]
        return {
            "username": u["username"],
            "email": u["email"],
            "emailVerified": True,
            "enabled": True,
            "firstName": u["first_name"],
            "lastName": u["last_name"],
            "attributes": {"position": [u.get("position", "")]},
            "credentials": [_password(ADMIN_PASSWORD if admin else USER_PASSWORD)],
            "groups": groups[u["username"]] + (["/platform-admins"] if admin else []),
        }

    group_mapper = {
        "name": "groups",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-group-membership-mapper",
        "config": {
            "claim.name": "groups",
            "full.path": "true",
            "id.token.claim": "true",
            "access.token.claim": "true",
            "userinfo.token.claim": "true",
        },
    }
    realm = {
        "realm": "foo",
        "enabled": True,
        "displayName": "Foo Corp",
        "groups": [
            {"name": "platform-admins"},
            {
                "name": "teams",
                "subGroups": [
                    {"name": n, "subGroups": [{"name": "leads"}]} for n in sorted(set(team_names))
                ],
            },
        ],
        "users": [person(u) for u in people.values()],
        "clients": [
            {
                # The console is a server-side app: a confidential client, code flow with PKCE.
                "clientId": "coworkers-console",
                "publicClient": False,
                "secret": console_secret,
                "standardFlowEnabled": True,
                "directAccessGrantsEnabled": False,
                "redirectUris": [f"{console_url}/auth/callback"],
                "attributes": {
                    "pkce.code.challenge.method": "S256",
                    "post.logout.redirect.uris": f"{console_url}/*",
                },
                "protocolMappers": [group_mapper],
            },
            {
                # Programs that call the integration API for a signed-in person (scripts, CLIs,
                # IDE assistants). A public client: the device flow, or the code flow with PKCE
                # on a loopback address. Its tokens name the API as their audience.
                "clientId": "coworkers-cli",
                "publicClient": True,
                "standardFlowEnabled": True,
                "directAccessGrantsEnabled": False,
                "redirectUris": ["http://127.0.0.1:8765/callback"],
                "attributes": {
                    "pkce.code.challenge.method": "S256",
                    "oauth2.device.authorization.grant.enabled": "true",
                },
                "protocolMappers": [
                    {
                        "name": "api-audience",
                        "protocol": "openid-connect",
                        "protocolMapper": "oidc-audience-mapper",
                        "config": {
                            "included.custom.audience": get_settings().api_audience,
                            "access.token.claim": "true",
                            "id.token.claim": "false",
                        },
                    }
                ],
            },
        ],
    }
    REALM_FILE.parent.mkdir(parents=True, exist_ok=True)
    REALM_FILE.write_text(json.dumps(realm))
    leads = sum(1 for g in groups.values() for x in g if x.endswith("/leads"))
    print(
        f"keycloak: {len(people)} people, {len(set(team_names))} teams, {leads} lead roles "
        f"-> {REALM_FILE}"
    )


def _paged(mm: httpx.Client, path: str, **params: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    page = 0
    while True:
        batch = mm.get(path, params={"page": page, "per_page": 200, **params})
        batch = batch.raise_for_status().json()
        out.extend(batch)
        if len(batch) < 200:
            return out
        page += 1


def _private(mm: httpx.Client, team_id: str) -> list[dict[str, Any]]:
    return _paged(mm, f"/teams/{team_id}/channels/private")


def _password(password: str) -> dict[str, str]:
    """Pre-hashed credential, so importing 3,000 people does not hash 3,000 passwords."""
    salt, iterations = os.urandom(16), 27500
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations, dklen=64)
    return {
        "type": "password",
        "secretData": json.dumps(
            {"value": base64.b64encode(digest).decode(), "salt": base64.b64encode(salt).decode()}
        ),
        "credentialData": json.dumps({"hashIterations": iterations, "algorithm": "pbkdf2-sha256"}),
    }


if __name__ == "__main__":
    main()
