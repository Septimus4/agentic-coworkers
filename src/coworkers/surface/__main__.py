"""Mattermost surface: ``python -m coworkers.surface``.

Holds one WebSocket per agent bot. It turns chat events into queued runs and delivers what
workers put in the outbox. It is the only process that holds bot tokens; it never calls a
model and never touches a source system.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import websockets
from cryptography.fernet import Fernet

from coworkers import approvals, telemetry
from coworkers.config import get_settings
from coworkers.store import audit, queue
from coworkers.store.db import Pool, apply_schema, open_pool
from coworkers.surface.mattermost import Mattermost

log = logging.getLogger("coworkers.surface")

RESTRICTED_REPLY = (
    "I can't work in this channel: it is restricted, and Foo's AI policy keeps restricted "
    "channels out of AI tools. Nothing from this message was stored or sent to a model. "
    "Ask me in a direct message or an open channel instead."
)
THREAD_CONTEXT = 12


class Bot:
    """One agent's presence in Mattermost."""

    def __init__(self, pool: Pool, agent: dict[str, Any], client: Mattermost) -> None:
        self.pool = pool
        self.agent_id: str = agent["id"]
        self.version: int = agent["published_version"]
        self.user_id: str = agent["bot_user_id"]
        self.mm = client
        self.listening: asyncio.Task[None] | None = None
        self._users: dict[str, str] = {}

    async def listen(self) -> None:
        while True:
            try:
                async with websockets.connect(
                    self.mm.websocket_url,
                    additional_headers={"Authorization": f"Bearer {self.mm.token}"},
                ) as ws:
                    log.info("%s connected", self.agent_id)
                    async for raw in ws:
                        event = json.loads(raw)
                        if event.get("event") == "posted":
                            await self.on_post(event["data"])
            except Exception:  # reconnect on anything; intake is idempotent
                log.exception("%s connection lost, retrying", self.agent_id)
                await asyncio.sleep(2)

    async def on_post(self, data: dict[str, Any]) -> None:
        post = json.loads(data["post"])
        if (
            post["user_id"] == self.user_id
            or post.get("type")
            or post.get("props", {}).get("from_bot")
        ):
            return
        direct = data.get("channel_type") == "D"
        mentioned = self.user_id in json.loads(data.get("mentions") or "[]")
        if not (direct or mentioned):
            return
        with telemetry.tracer.start_as_current_span(
            "mattermost.message",
            kind=telemetry.trace.SpanKind.CONSUMER,
            attributes={
                "gen_ai.agent.name": self.agent_id,
                "coworkers.surface": "mattermost",
                "coworkers.venue.restricted": data.get("channel_type") in ("P", "G"),
            },
        ) as span:
            run_id = await self.accept(post, data)
            if run_id:
                span.set_attribute("coworkers.run.id", str(run_id))

    async def accept(self, post: dict[str, Any], data: dict[str, Any]) -> Any:
        """Refuse a restricted venue, or queue a run. Returns the run id if one was created."""
        root_id = post.get("root_id") or post["id"]

        # Venue floor, before anything is stored or any model is involved.
        if data.get("channel_type") in ("P", "G"):
            await self.mm.reply(post["channel_id"], root_id, RESTRICTED_REPLY)
            async with self.pool.connection() as conn, conn.transaction():
                await audit.append(
                    conn,
                    "venue.refused",
                    agent_id=self.agent_id,
                    detail={
                        "channel_id": post["channel_id"],
                        "policy": "platform.floor.restricted-venue",
                    },
                )
            return None

        venue = {
            "surface": "mattermost",
            "channel_id": post["channel_id"],
            "channel_name": data.get("channel_name"),
            "channel_type": data.get("channel_type"),
            "root_id": root_id,
            "post_id": post["id"],
            "restricted": False,
        }
        run_id = await queue.enqueue(
            self.pool,
            agent_id=self.agent_id,
            agent_version=self.version,
            event_key=f"mattermost:{post['id']}:{self.agent_id}",
            principal=await self.username(post["user_id"]),
            venue=venue,
            input={"text": post["message"], "thread": await self.thread(post, root_id)},
            trace_context=telemetry.carrier(),
        )
        if run_id:
            await self.mm.react(self.user_id, post["id"], "eyes")
        return run_id

    async def username(self, user_id: str) -> str:
        if user_id not in self._users:
            self._users[user_id] = (await self.mm.get(f"/users/{user_id}"))["username"]
        return self._users[user_id]

    async def thread(self, post: dict[str, Any], root_id: str) -> list[dict[str, str]]:
        """Earlier messages of the same thread, so short questions have their context."""
        if root_id == post["id"]:
            return []
        data = await self.mm.get(f"/posts/{root_id}/thread")
        earlier = [data["posts"][i] for i in data["order"] if i != post["id"]]
        earlier.sort(key=lambda p: p["create_at"])
        return [
            {"by": await self.username(p["user_id"]), "text": p["message"]}
            for p in earlier[-THREAD_CONTEXT:]
        ]


BUTTONS = (
    ("approve", "Approve", "good"),
    ("approve_30d", f"Approve, and allow for {approvals.STANDING_DAYS} days", "default"),
    ("decline", "Decline", "danger"),
)


def approval_card(venue: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """The exact action and arguments, with buttons only the surface could have signed."""
    settings = get_settings()
    arguments = payload["arguments"]
    return {
        "channel_id": venue["channel_id"],
        "root_id": venue["root_id"],
        "message": f"@{payload['approver']} I need your decision before I do this in your name.",
        "props": {
            "attachments": [
                {
                    "title": payload["action"],
                    "fields": [
                        {"title": key, "value": str(value), "short": len(str(value)) < 40}
                        for key, value in arguments.items()
                    ],
                    "actions": [
                        {
                            "id": choice.replace("_", ""),
                            "name": label,
                            "style": style,
                            "integration": {
                                "url": f"{settings.callback_url}/mattermost/actions",
                                "context": {
                                    "approval_id": payload["approval_id"],
                                    "choice": choice,
                                    "sig": approvals.sign(
                                        settings.action_secret, payload["approval_id"], choice
                                    ),
                                },
                            },
                        }
                        for choice, label, style in BUTTONS
                    ],
                }
            ]
        },
    }


async def deliver(pool: Pool, bots: dict[str, Bot]) -> None:
    """Post what workers left in the outbox. Claimed with SKIP LOCKED so replicas can share."""
    while True:
        async with pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "SELECT o.id, o.kind, o.payload, r.agent_id, r.venue, r.trace_context "
                "FROM outbox o JOIN runs r ON r.id = o.run_id WHERE o.delivered_at IS NULL "
                "AND r.venue->>'surface' = 'mattermost' "
                "ORDER BY o.id FOR UPDATE OF o SKIP LOCKED LIMIT 10"
            )
            rows = await cur.fetchall()
            for row in rows:
                bot = bots.get(row["agent_id"])
                if bot is None:
                    continue
                venue = row["venue"]
                try:
                    with telemetry.tracer.start_as_current_span(
                        f"mattermost.deliver {row['kind']}",
                        context=telemetry.context_from(row["trace_context"]),
                        kind=telemetry.trace.SpanKind.PRODUCER,
                    ):
                        if row["kind"] == "approval":
                            await bot.mm.post("/posts", approval_card(venue, row["payload"]))
                        else:
                            await bot.mm.reply(
                                venue["channel_id"], venue["root_id"], row["payload"]["text"]
                            )
                except Exception:
                    # One undeliverable message must not stop delivery of the others.
                    log.exception("outbox %s could not be delivered; dropping it", row["id"])
                await conn.execute(
                    "UPDATE outbox SET delivered_at = now() WHERE id = %s", (row["id"],)
                )
        if not rows:
            await asyncio.sleep(0.5)


async def follow_registry(pool: Pool, bots: dict[str, Bot], fernet: Fernet, url: str) -> None:
    """Keep the set of bots in step with the registry, with no restart.

    A newly published agent starts listening within seconds; a suspended one stops listening
    at once (the kill switch) but can still deliver what its finished runs produced.
    """
    while True:
        async with pool.connection() as conn:
            cur = await conn.execute(
                "SELECT a.id, a.status, a.published_version, a.bot_user_id, c.token_enc "
                "FROM agents a JOIN bot_credentials c ON c.agent_id = a.id "
                "WHERE a.bot_user_id IS NOT NULL AND a.published_version IS NOT NULL"
            )
            agents = await cur.fetchall()
        for agent in agents:
            bot = bots.get(agent["id"])
            if bot is None:
                token = fernet.decrypt(bytes(agent["token_enc"])).decode()
                bot = bots[agent["id"]] = Bot(pool, agent, Mattermost(url, token))
            bot.version = agent["published_version"]
            live = agent["status"] == "published"
            if live and bot.listening is None:
                bot.listening = asyncio.create_task(bot.listen())
                log.info("%s is listening (version %s)", bot.agent_id, bot.version)
            elif not live and bot.listening is not None:
                bot.listening.cancel()
                bot.listening = None
                log.info("%s stopped listening: %s", bot.agent_id, agent["status"])
        await asyncio.sleep(2)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    telemetry.setup("surface")
    settings = get_settings()
    pool = await open_pool(settings.database_url)
    await apply_schema(pool)
    fernet = Fernet(settings.secret_key.encode())
    bots: dict[str, Bot] = {}
    log.info("surface up")
    await asyncio.gather(
        deliver(pool, bots), follow_registry(pool, bots, fernet, settings.mattermost_url)
    )


if __name__ == "__main__":
    asyncio.run(main())
