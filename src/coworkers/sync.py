"""Load source and agent manifests into the registry: ``python -m coworkers.sync``.

Manifests are the reviewed, versioned definition of an agent or a source. Syncing is
idempotent: an unchanged agent keeps its version, a changed one gets a new immutable version.
This is the file-based path; the console will write the same records.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import httpx2
import yaml
from cryptography.fernet import Fernet
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from psycopg.types.json import Jsonb

from coworkers.config import Settings, get_settings
from coworkers.store import audit
from coworkers.store.db import Pool, apply_schema, open_pool
from coworkers.sts import TokenIssuer
from coworkers.surface.mattermost import Mattermost

BOOTSTRAP_APPROVER = "platform-bootstrap"


async def main() -> None:
    settings = get_settings()
    pool = await open_pool(settings.database_url)
    await apply_schema(pool)
    issuer = TokenIssuer.from_file(settings.sts_key_file, settings.sts_issuer)
    for path in sorted(Path("sources").glob("*.yaml")):
        await sync_source(pool, issuer, yaml.safe_load(path.read_text()))
    admin = Mattermost(settings.mattermost_url, settings.mattermost_admin_token)
    for path in sorted(Path("agents").glob("*.yaml")):
        await sync_agent(pool, settings, admin, yaml.safe_load(path.read_text()))
    await pool.close()


async def sync_source(pool: Pool, issuer: TokenIssuer, manifest: dict[str, Any]) -> None:
    source = manifest["id"]
    url: str = os.environ.get(f"SOURCE_{source.upper()}_URL") or manifest["url"]
    manifest = {**manifest, "url": url, "audience": url}
    # Listing tools needs a valid token for that connector, like every other request.
    token = issuer.mint(
        subject="platform",
        actors=["platform:sync"],
        audience=url,
        scope=f"{source}.discover",
        arguments={},
        run_id="-",
        decision_id="-",
    )
    async with (
        httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http,
        Client(streamable_http_client(url, http_client=http)) as client,
    ):
        tools = (await client.list_tools()).tools
    manifest["tools"] = [
        {"name": t.name, "description": t.description or "", "parameters": t.input_schema}
        for t in tools
    ]
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO sources (id, owner, manifest, healthy, checked_at) "
            "VALUES (%s, %s, %s, true, now()) ON CONFLICT (id) DO UPDATE SET "
            "owner = EXCLUDED.owner, manifest = EXCLUDED.manifest, healthy = true, "
            "checked_at = now()",
            (source, manifest["owner"], Jsonb(manifest)),
        )
    print(f"source {source}: {[t.name for t in tools]}")


async def sync_agent(
    pool: Pool, settings: Settings, admin: Mattermost, manifest: dict[str, Any]
) -> None:
    agent = manifest["id"]
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO agents (id, home_channel, sponsor) VALUES (%s, %s, %s) "
            "ON CONFLICT (id) DO UPDATE SET home_channel = EXCLUDED.home_channel, "
            "sponsor = EXCLUDED.sponsor",
            (agent, manifest["home_channel"], manifest["sponsor"]),
        )
        cur = await conn.execute(
            "SELECT version, manifest FROM agent_versions WHERE agent_id = %s "
            "ORDER BY version DESC LIMIT 1",
            (agent,),
        )
        latest = await cur.fetchone()
        version = latest["version"] if latest else 0
        if not latest or latest["manifest"] != manifest:
            version += 1
            await conn.execute(
                "INSERT INTO agent_versions (agent_id, version, manifest, created_by) "
                "VALUES (%s, %s, %s, %s)",
                (agent, version, Jsonb(manifest), manifest["sponsor"]),
            )
            await audit.append(
                conn,
                "agent.version",
                principal=manifest["sponsor"],
                agent_id=agent,
                detail={"version": version},
            )
        for source in manifest.get("sources", []):
            await conn.execute(
                "INSERT INTO grants (agent_id, source_id, requested_by, approved_by) "
                "SELECT %s, %s, %s, %s WHERE NOT EXISTS (SELECT 1 FROM grants WHERE "
                "agent_id = %s AND source_id = %s AND action IS NULL AND revoked_at IS NULL)",
                (agent, source, manifest["sponsor"], BOOTSTRAP_APPROVER, agent, source),
            )
        cur = await conn.execute("SELECT bot_user_id FROM agents WHERE id = %s", (agent,))
        row = await cur.fetchone()
        bot_user_id = row["bot_user_id"] if row else None

    if not bot_user_id:
        bot_user_id, token = await provision_bot(admin, manifest)
        encrypted = Fernet(settings.secret_key.encode()).encrypt(token.encode())
        async with pool.connection() as conn, conn.transaction():
            await conn.execute(
                "UPDATE agents SET bot_user_id = %s WHERE id = %s", (bot_user_id, agent)
            )
            await conn.execute(
                "INSERT INTO bot_credentials (agent_id, token_enc) VALUES (%s, %s) "
                "ON CONFLICT (agent_id) DO UPDATE SET token_enc = EXCLUDED.token_enc, "
                "rotated_at = now()",
                (agent, encrypted),
            )
    await join_channels(admin, bot_user_id, manifest)
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE agents SET status = 'published', published_version = %s WHERE id = %s",
            (version, agent),
        )
    print(f"agent {agent}: version {version}, published")


async def provision_bot(admin: Mattermost, manifest: dict[str, Any]) -> tuple[str, str]:
    """Each agent is its own Mattermost bot account: a visible, removable identity."""
    body = {
        "username": manifest["id"],
        "display_name": manifest["display_name"],
        "description": manifest["description"][:1024],
    }
    created = await admin.post("/bots", body, ok=(400,))
    if "user_id" in created:
        user_id = created["user_id"]
    else:
        user_id = (await admin.get(f"/users/username/{manifest['id']}"))["id"]
    token = await admin.post(f"/users/{user_id}/tokens", {"description": "coworkers surface"})
    return user_id, token["token"]


async def join_channels(admin: Mattermost, bot_user_id: str, manifest: dict[str, Any]) -> None:
    team = await admin.get("/teams/name/foo")
    await admin.post(
        f"/teams/{team['id']}/members",
        {"team_id": team["id"], "user_id": bot_user_id},
        ok=(400, 403),
    )
    for name in {manifest["home_channel"], *manifest.get("channels", [])}:
        channel = await admin.get(f"/teams/{team['id']}/channels/name/{name}")
        await admin.post(
            f"/channels/{channel['id']}/members", {"user_id": bot_user_id}, ok=(400, 403)
        )


if __name__ == "__main__":
    asyncio.run(main())
