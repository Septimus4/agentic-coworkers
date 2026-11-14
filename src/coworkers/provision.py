"""Provisioner: ``python -m coworkers.provision``. Gives each live agent its chat identity.

It watches the registry. For every published agent it makes sure a Mattermost bot account
exists, stores that bot's token encrypted for the surface, and keeps the bot's channel
memberships in step with the live version. So an agent approved in the console appears in
chat a few seconds later, with nobody touching Mattermost.

This is the only process that holds the Mattermost admin credential, and it does nothing
else with it. In production that credential is an account limited to managing bots.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
from cryptography.fernet import Fernet

from coworkers.config import get_settings
from coworkers.store import audit
from coworkers.store.db import Pool, apply_schema, open_pool
from coworkers.surface.mattermost import Mattermost

log = logging.getLogger("coworkers.provision")
INTERVAL_SECONDS = 3


class NameTaken(Exception):
    """The agent's name belongs to a person in Mattermost. Never take over that account."""


async def provision_bot(admin: Mattermost, manifest: dict[str, Any]) -> tuple[str, str]:
    """Each agent is its own Mattermost bot account: a visible, removable identity."""
    name = manifest["id"]
    body = {
        "username": name,
        "display_name": manifest.get("display_name", name),
        "description": manifest.get("description", "")[:1024],
    }
    created = await admin.post("/bots", body, ok=(400,))
    if "user_id" in created:
        user_id = created["user_id"]
    else:
        # The username exists already. Reuse it only if it is a bot: issuing a token for a
        # person's account would let the agent act as that person.
        existing = await admin.get(f"/users/username/{name}")
        if not existing.get("is_bot"):
            raise NameTaken(name)
        user_id = existing["id"]
    token = await admin.post(f"/users/{user_id}/tokens", {"description": "coworkers surface"})
    return user_id, token["token"]


async def join_channels(admin: Mattermost, bot_user_id: str, manifest: dict[str, Any]) -> None:
    """Add the bot to its team channel and the open channels its version lists."""
    team = await admin.get("/teams/name/foo")
    await admin.post(
        f"/teams/{team['id']}/members",
        {"team_id": team["id"], "user_id": bot_user_id},
        ok=(400, 403),
    )
    for name in {manifest["home_channel"], *manifest.get("channels", [])}:
        try:
            channel = await admin.get(f"/teams/{team['id']}/channels/name/{name}")
        except httpx.HTTPStatusError:
            log.warning("%s: channel %s does not exist, skipped", manifest["id"], name)
            continue
        if channel["type"] != "O":
            # Restricted venues are refused anyway; do not even place the bot there.
            log.info("%s: channel %s is not open, skipped", manifest["id"], name)
            continue
        await admin.post(
            f"/channels/{channel['id']}/members", {"user_id": bot_user_id}, ok=(400, 403)
        )


async def reconcile(pool: Pool, admin: Mattermost, fernet: Fernet) -> int:
    """Bring chat in line with the registry. Returns how many agents were changed."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT a.id, a.bot_user_id, a.published_version, v.manifest, "
            "c.agent_id IS NOT NULL AS has_token FROM agents a "
            "JOIN agent_versions v ON v.agent_id = a.id AND v.version = a.published_version "
            "LEFT JOIN bot_credentials c ON c.agent_id = a.id "
            "WHERE a.status = 'published' AND a.provision_error IS NULL "
            "AND (c.agent_id IS NULL OR a.provisioned_version IS DISTINCT FROM a.published_version)"
        )
        pending = await cur.fetchall()
    for agent in pending:
        bot_user_id = agent["bot_user_id"]
        try:
            if not agent["has_token"]:
                bot_user_id, token = await provision_bot(admin, agent["manifest"])
                async with pool.connection() as conn, conn.transaction():
                    await conn.execute(
                        "UPDATE agents SET bot_user_id = %s WHERE id = %s",
                        (bot_user_id, agent["id"]),
                    )
                    await conn.execute(
                        "INSERT INTO bot_credentials (agent_id, token_enc) VALUES (%s, %s) "
                        "ON CONFLICT (agent_id) DO UPDATE SET token_enc = EXCLUDED.token_enc, "
                        "rotated_at = now()",
                        (agent["id"], fernet.encrypt(token.encode())),
                    )
                    await audit.append(
                        conn, "agent.bot-provisioned", agent_id=agent["id"], detail={}
                    )
            await join_channels(admin, bot_user_id, agent["manifest"])
            error = None
        except NameTaken:
            error = (
                "This name belongs to a person in Mattermost. Create the agent under another name."
            )
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE agents SET provisioned_version = %s, provision_error = %s WHERE id = %s",
                (None if error else agent["published_version"], error, agent["id"]),
            )
        log.info("%s: %s", agent["id"], error or f"version {agent['published_version']} in chat")
    return len(pending)


async def main(*, once: bool = False) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = get_settings()
    pool = await open_pool(settings.secret("database_url"))
    await apply_schema(pool)
    admin = Mattermost(settings.mattermost_url, settings.secret("mattermost_admin_token"))
    fernet = Fernet(settings.secret("secret_key").encode())
    log.info("provisioner up")
    while True:
        try:
            await reconcile(pool, admin, fernet)
        except Exception:  # keep watching; the next pass retries
            log.exception("reconcile failed")
        if once:
            break
        await asyncio.sleep(INTERVAL_SECONDS)
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
