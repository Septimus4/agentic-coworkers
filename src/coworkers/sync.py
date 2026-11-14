"""Load source and agent manifests into the registry: ``python -m coworkers.sync``.

Manifests are the reviewed, versioned definition of an agent or a source. Syncing is
idempotent: an unchanged agent keeps its version, a changed one gets a new immutable version.
This is the file-based path, where the review happens in the pull request that changes the
manifest; the console writes the same records with a second team member approving.
Chat identities are not created here: the provisioner does that for every published agent.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import httpx2
import yaml
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from psycopg.types.json import Jsonb

from coworkers.config import get_settings
from coworkers.store import audit
from coworkers.store.db import Pool, apply_schema, open_pool
from coworkers.sts import TokenIssuer

BOOTSTRAP_APPROVER = "platform-bootstrap"


async def main() -> None:
    settings = get_settings()
    pool = await open_pool(settings.secret("database_url"))
    await apply_schema(pool)
    issuer = TokenIssuer.from_file(settings.sts_key_file, settings.sts_issuer)
    for path in sorted(Path("sources").glob("*.yaml")):
        await sync_source(pool, issuer, yaml.safe_load(path.read_text()))
    for path in sorted(Path("agents").glob("*.yaml")):
        await sync_agent(pool, yaml.safe_load(path.read_text()))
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


async def sync_agent(pool: Pool, manifest: dict[str, Any]) -> None:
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
                "INSERT INTO agent_versions (agent_id, version, manifest, created_by, "
                "approved_by, approved_at) VALUES (%s, %s, %s, %s, %s, now())",
                (agent, version, Jsonb(manifest), manifest["sponsor"], BOOTSTRAP_APPROVER),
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
        # Published by the pipeline that merged the manifest; the provisioner does the rest.
        await conn.execute(
            "UPDATE agents SET status = 'published', published_version = %s WHERE id = %s",
            (version, agent),
        )
    print(f"agent {agent}: version {version}, published")


if __name__ == "__main__":
    asyncio.run(main())
