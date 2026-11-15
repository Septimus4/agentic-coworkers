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
from sqlalchemy import Text, exists, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert

from coworkers.config import get_settings
from coworkers.store import audit
from coworkers.store.db import Pool, apply_schema, fetch_one, open_pool
from coworkers.store.tables import agent_versions, agents, grants, sources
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
    await pool.dispose()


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
    row = insert(sources).values(
        id=source, owner=manifest["owner"], manifest=manifest, healthy=True, checked_at=func.now()
    )
    row = row.on_conflict_do_update(
        index_elements=[sources.c.id],
        set_={
            "owner": row.excluded.owner,
            "manifest": row.excluded.manifest,
            "healthy": True,
            "checked_at": func.now(),
        },
    )
    async with pool.begin() as conn:
        await conn.execute(row)
    print(f"source {source}: {[t.name for t in tools]}")


async def sync_agent(pool: Pool, manifest: dict[str, Any]) -> None:
    agent = manifest["id"]
    registered = insert(agents).values(
        id=agent, home_channel=manifest["home_channel"], sponsor=manifest["sponsor"]
    )
    registered = registered.on_conflict_do_update(
        index_elements=[agents.c.id],
        set_={
            "home_channel": registered.excluded.home_channel,
            "sponsor": registered.excluded.sponsor,
        },
    )
    async with pool.begin() as conn:
        await conn.execute(registered)
        latest = await fetch_one(
            conn,
            select(agent_versions.c.version, agent_versions.c.manifest)
            .where(agent_versions.c.agent_id == agent)
            .order_by(agent_versions.c.version.desc())
            .limit(1),
        )
        version = latest["version"] if latest else 0
        if not latest or latest["manifest"] != manifest:
            version += 1
            await conn.execute(
                agent_versions.insert().values(
                    agent_id=agent,
                    version=version,
                    manifest=manifest,
                    created_by=manifest["sponsor"],
                    approved_by=BOOTSTRAP_APPROVER,
                    approved_at=func.now(),
                )
            )
            await audit.append(
                conn,
                "agent.version",
                principal=manifest["sponsor"],
                agent_id=agent,
                detail={"version": version},
            )
        for source in manifest.get("sources", []):
            held = exists().where(
                grants.c.agent_id == agent,
                grants.c.source_id == source,
                grants.c.action.is_(None),
                grants.c.revoked_at.is_(None),
            )
            values = select(
                *(
                    literal(v, Text)
                    for v in (agent, source, manifest["sponsor"], BOOTSTRAP_APPROVER)
                )
            ).where(~held)
            await conn.execute(
                grants.insert().from_select(
                    ["agent_id", "source_id", "requested_by", "approved_by"], values
                )
            )
        # Published by the pipeline that merged the manifest; the provisioner does the rest.
        await conn.execute(
            update(agents)
            .where(agents.c.id == agent)
            .values(status="published", published_version=version)
        )
    print(f"agent {agent}: version {version}, published")


if __name__ == "__main__":
    asyncio.run(main())
