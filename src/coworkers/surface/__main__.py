"""Mattermost surface: ``python -m coworkers.surface``.

Holds one WebSocket per agent bot. It turns chat events into queued runs and delivers what
workers put in the outbox. It is the only process that holds bot tokens; it never calls a
model and never touches a source system.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import suppress
from datetime import timedelta
from typing import Any

import websockets
from cryptography.fernet import Fernet
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from coworkers import approvals, telemetry
from coworkers.audience import restricted
from coworkers.config import get_settings
from coworkers.skills import Skill, skills_of
from coworkers.store import audit, queue
from coworkers.store.db import Conn, Pool, apply_schema, connect_alone, fetch_all, open_pool
from coworkers.store.tables import actions, agent_versions, agents, bot_credentials, outbox, runs
from coworkers.surface.mattermost import Mattermost

log = logging.getLogger("coworkers.surface")

RESTRICTED_REPLY = (
    "I can't work in this channel: it is restricted, and Foo's AI policy keeps restricted "
    "channels out of AI tools. Nothing from this message was stored or sent to a model. "
    "Ask me in a direct message or an open channel instead."
)
ELSEWHERE = (
    "I'm not set up to work in ~{here}. Ask me in {where}. Nothing from this message was "
    "stored or sent to a model."
)
SLOW_DOWN = "That is a lot of questions in one minute. Give me a moment, then ask again."
THREAD_CONTEXT = 12  # earlier messages of a thread given to the agent
THREAD_CHARS = 1_000  # of each: the thread is context for a short question, not a source
MAX_OFFERED = 3


MENU_WORDS = {"", "help", "?", "hi", "hello"}
NOTICE = (
    ":lock: @{user} {what} in a direct message: it uses {sources} that not everyone in this "
    "channel can open.{share}"
)


def _listed(sources: list[str]) -> str:
    if not sources:
        return "earlier results"
    return sources[0] if len(sources) == 1 else ", ".join(sources[:-1]) + " and " + sources[-1]


def button(
    action_id: str, label: str, context: dict[str, str], style: str = "default"
) -> dict[str, Any]:
    """A button whose click reaches the API. Mattermost keeps the context on the server."""
    return {
        "id": re.sub(r"[^a-z0-9]", "", action_id.lower()),  # Mattermost allows letters and digits
        "name": label,
        "style": style,
        "integration": {
            "url": f"{get_settings().callback_url}/mattermost/actions",
            "context": context,
        },
    }


def skill_buttons(run_id: Any, offered: list[Skill]) -> list[dict[str, Any]]:
    secret = get_settings().secret("action_secret")
    return [
        button(
            f"skill{skill.id}",
            skill.label,
            {
                "kind": "skill",
                "run_id": str(run_id),
                "skill": skill.id,
                "sig": approvals.sign(secret, "skill", str(run_id), skill.id),
            },
        )
        for skill in offered[:MAX_OFFERED]
    ]


def approval_card(where: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
    """The exact action and arguments, with buttons only the surface could have signed."""
    secret = get_settings().secret("action_secret")
    approval_id = payload["approval_id"]
    return {
        **where,
        "message": f"@{payload['approver']} I need your decision before I do this in your name.",
        "props": {
            "attachments": [
                {
                    "title": payload["action"],
                    "fields": [
                        {"title": key, "value": str(value), "short": len(str(value)) < 40}
                        for key, value in payload["arguments"].items()
                    ],
                    "actions": [
                        button(
                            choice,
                            label,
                            {
                                "approval_id": approval_id,
                                "choice": choice,
                                "sig": approvals.sign(secret, approval_id, choice),
                            },
                            style,
                        )
                        for choice, label, style in BUTTONS
                    ],
                }
            ]
        },
    }


class Bot:
    """One agent's presence in Mattermost."""

    def __init__(self, pool: Pool, agent: dict[str, Any], client: Mattermost) -> None:
        self.pool = pool
        self.agent_id: str = agent["id"]
        self.version: int = agent["published_version"]
        self.user_id: str = agent["bot_user_id"]
        self.manifest: dict[str, Any] = agent["manifest"]
        self.mm = client
        self.listening: asyncio.Task[None] | None = None
        self._users: dict[str, str] = {}
        self._channels: dict[str, dict[str, Any]] = {}
        self._direct: dict[str, str] = {}

    @property
    def skills(self) -> list[Skill]:
        return skills_of(self.manifest)

    @property
    def channels(self) -> list[str]:
        """Where its team put it. Chat adds every bot to the default channels as well, so
        being a member of a channel is not the same as being meant to work there."""
        home = self.manifest.get("home_channel")
        listed = [c for c in self.manifest.get("channels") or [] if c != home]
        return [home, *listed] if home else listed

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
                        elif event.get("event") == "reaction_added":
                            await self.on_reaction(event["data"])
            except Exception:  # reconnect on anything; intake is idempotent
                log.exception("%s connection lost, retrying", self.agent_id)
                await asyncio.sleep(2)

    # --- Intake: a mention, a direct message, or a reaction ----------------------------------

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
        await self.intake(
            post,
            user_id=post["user_id"],
            channel_type=data.get("channel_type", ""),
            channel_name=data.get("channel_name", ""),
            text=post["message"],
            event_key=f"mattermost:{post['id']}:{self.agent_id}",
        )

    async def on_reaction(self, data: dict[str, Any]) -> None:
        """An emoji that stands for one of this agent's skills, put on any message."""
        reaction = json.loads(data["reaction"])
        skill = next((s for s in self.skills if s.emoji == reaction["emoji_name"]), None)
        if skill is None or reaction["user_id"] == self.user_id:
            return
        post = await self.mm.get(f"/posts/{reaction['post_id']}")
        channel = await self.channel(post["channel_id"])
        author = await self.username(post["user_id"])
        await self.intake(
            post,
            user_id=reaction["user_id"],
            channel_type=channel["type"],
            channel_name=channel["name"],
            text=f"{skill.prompt}\n\nThe message this is about, written by {author}:\n"
            f"{post['message']}",
            event_key=f"mattermost:reaction:{post['id']}:{skill.id}:{reaction['user_id']}:"
            f"{self.agent_id}",
            skill=skill.id,
        )

    async def intake(self, post: dict[str, Any], *, channel_type: str, **request: Any) -> None:
        with telemetry.tracer.start_as_current_span(
            "mattermost.message",
            kind=telemetry.trace.SpanKind.CONSUMER,
            attributes={
                "gen_ai.agent.name": self.agent_id,
                "coworkers.surface": "mattermost",
                "coworkers.venue.restricted": channel_type in ("P", "G"),
            },
        ) as span:
            run_id = await self.accept(post, channel_type=channel_type, **request)
            if run_id:
                span.set_attribute("coworkers.run.id", str(run_id))

    async def accept(
        self,
        post: dict[str, Any],
        *,
        user_id: str,
        channel_type: str,
        channel_name: str,
        text: str,
        event_key: str,
        skill: str | None = None,
    ) -> Any:
        """Refuse a restricted venue, show the menu, or queue a run. Returns the run id."""
        root_id = post.get("root_id") or post["id"]

        # Venue floor, before anything is stored or any model is involved.
        if channel_type in ("P", "G"):
            await self.mm.reply(post["channel_id"], root_id, RESTRICTED_REPLY)
            async with self.pool.begin() as conn:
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

        # The channels its team listed, and direct messages. Not stored either.
        if channel_type != "D" and channel_name not in self.channels:
            listed = ", ".join(f"~{c}" for c in self.channels)
            where = f"{listed} or a direct message" if listed else "a direct message"
            await self.mm.reply(
                post["channel_id"], root_id, ELSEWHERE.format(here=channel_name, where=where)
            )
            async with self.pool.begin() as conn:
                await audit.append(
                    conn,
                    "venue.refused",
                    agent_id=self.agent_id,
                    detail={"channel_id": post["channel_id"], "policy": "agent.channels"},
                )
            return None

        principal = await self.username(user_id)
        limit = get_settings().runs_per_person_per_minute
        if await queue.started_recently(self.pool, principal) >= limit:
            await self.mm.reply(post["channel_id"], root_id, SLOW_DOWN)
            return None

        venue = {
            "surface": "mattermost",
            "channel_id": post["channel_id"],
            "channel_name": channel_name,
            "channel_type": channel_type,
            "root_id": root_id,
            "post_id": post["id"],
            "user_id": user_id,
            "restricted": False,
        }
        # Mentioned with nothing to do: offer the skills instead of asking for a prompt.
        asked = re.sub(rf"@{re.escape(self.agent_id)}\b", "", text).strip().lower()
        menu = skill is None and bool(self.skills) and asked in MENU_WORDS
        run_id = await queue.enqueue(
            self.pool,
            agent_id=self.agent_id,
            agent_version=self.version,
            event_key=event_key,
            principal=principal,
            venue=venue,
            input={
                "text": "" if menu else text,
                "thread": await self.thread(post, root_id),
                **({"skill": skill} if skill else {}),
            },
            trace_context=telemetry.carrier(),
            answered=menu,
        )
        if run_id is None:
            return None
        if menu:
            await self.mm.post(
                "/posts",
                {
                    "channel_id": post["channel_id"],
                    "root_id": root_id,
                    "message": f"{self.manifest.get('description', '')}\n"
                    "Pick one, or just ask me in your own words.",
                    "props": {"attachments": [{"actions": skill_buttons(run_id, self.skills)}]},
                },
            )
        else:
            await self.mm.react(self.user_id, post["id"], "eyes")
        return run_id

    async def username(self, user_id: str) -> str:
        if user_id not in self._users:
            self._users[user_id] = (await self.mm.get(f"/users/{user_id}"))["username"]
        return self._users[user_id]

    async def channel(self, channel_id: str) -> dict[str, Any]:
        if channel_id not in self._channels:
            self._channels[channel_id] = await self.mm.get(f"/channels/{channel_id}")
        return self._channels[channel_id]

    async def thread(self, post: dict[str, Any], root_id: str) -> list[dict[str, str]]:
        """Earlier messages of the same thread, so short questions have their context."""
        if root_id == post["id"]:
            return []
        data = await self.mm.get(f"/posts/{root_id}/thread")
        earlier = [data["posts"][i] for i in data["order"] if i != post["id"]]
        earlier.sort(key=lambda p: p["create_at"])
        return [
            {"by": await self.username(p["user_id"]), "text": p["message"][:THREAD_CHARS]}
            for p in earlier[-THREAD_CONTEXT:]
        ]

    # --- Delivery: to the room, or to the asker alone ------------------------------------------

    async def deliver(self, row: dict[str, Any]) -> None:
        """Post one outbox message where its audience allows (see ``coworkers.audience``)."""
        venue, payload = row["venue"], row["payload"]
        shared_by = payload.get("shared_by")
        room = {"channel_id": venue["channel_id"], "root_id": venue["root_id"]}
        in_room = venue.get("channel_type") != "D"
        private = in_room and row["restricted"] and not shared_by
        where = room
        if private:
            where = {"channel_id": await self.direct_channel(venue["user_id"]), "root_id": ""}

        if row["kind"] == "approval":
            await self.mm.post("/posts", approval_card(where, payload))
        else:
            text, actions = payload["text"], []
            if shared_by:
                text += f"\n\n_Shared here by @{shared_by}._"
            elif row["state"] == "done":
                offered = [s for s in self.skills if s.id != row["skill"]]
                actions = skill_buttons(row["run_id"], offered)
            if private:
                link = f"{get_settings().mattermost_public_url}/foo/pl/{venue['post_id']}"
                text = f"About [your question in ~{venue['channel_name']}]({link}):\n\n{text}"
                context = {
                    "kind": "share",
                    "run_id": str(row["run_id"]),
                    "sig": approvals.sign(
                        get_settings().secret("action_secret"), "share", str(row["run_id"])
                    ),
                }
                label = f"Share in {venue['channel_name']}"
                actions.insert(0, button("share", label, context, "primary"))
            attachments = [{"actions": actions}] if actions else []
            await self.mm.post(
                "/posts", {**where, "message": text, "props": {"attachments": attachments}}
            )

        if private:
            reply = row["kind"] != "approval"
            notice = NOTICE.format(
                user=row["principal"],
                what="I answered you" if reply else "I sent you a request to approve",
                sources=_listed(row["restricted_sources"]),
                share=" You can share the answer here from there." if reply else "",
            )
            await self.mm.reply(room["channel_id"], room["root_id"], notice)

    async def direct_channel(self, user_id: str) -> str:
        if user_id not in self._direct:
            channel = await self.mm.post("/channels/direct", [self.user_id, user_id])
            self._direct[user_id] = channel["id"]
        return self._direct[user_id]


BUTTONS = (
    ("approve", "Approve", "good"),
    ("approve_30d", f"Approve, and allow for {approvals.STANDING_DAYS} days", "default"),
    ("decline", "Decline", "danger"),
)

RETRY = timedelta(seconds=15)
GIVE_UP_AFTER = timedelta(minutes=10)


def _waiting(bots: list[str]) -> Any:
    """Each waiting message with what the audience rule needs: did its run read anything
    that not every employee may see, and from which sources."""
    source = func.split_part(actions.c.action, ".", 1).label("source")
    sources_read = (
        select(source)
        .distinct()
        .where(actions.c.run_id == runs.c.id, actions.c.result["restricted"].astext == "true")
        .order_by(source)
        .scalar_subquery()
    )
    return (
        select(
            outbox.c.id,
            outbox.c.kind,
            outbox.c.payload,
            runs.c.id.label("run_id"),
            runs.c.agent_id,
            runs.c.principal,
            runs.c.venue,
            runs.c.state,
            runs.c.input["skill"].astext.label("skill"),
            runs.c.trace_context,
            restricted(runs).label("restricted"),
            func.array(sources_read).label("restricted_sources"),
        )
        .join(runs, runs.c.id == outbox.c.run_id)
        .where(
            outbox.c.delivered_at.is_(None),
            or_(outbox.c.retry_at.is_(None), outbox.c.retry_at < func.now()),
            # Only what this process can post: messages of a suspended agent wait, without
            # holding up everyone else's.
            runs.c.venue["surface"].astext == "mattermost",
            runs.c.agent_id.in_(bots),
        )
        .order_by(outbox.c.id)
        .limit(10)
        .with_for_update(of=outbox, skip_locked=True)
    )


async def deliver_once(pool: Pool, bots: dict[str, Bot]) -> int:
    """Post what workers left in the outbox. Claimed with SKIP LOCKED so replicas can share."""
    async with pool.begin() as conn:
        rows = await fetch_all(conn, _waiting(list(bots)))
        for row in rows:
            this = outbox.c.id == row["id"]
            try:
                with telemetry.tracer.start_as_current_span(
                    f"mattermost.deliver {row['kind']}",
                    context=telemetry.context_from(row["trace_context"]),
                    kind=telemetry.trace.SpanKind.PRODUCER,
                    attributes={"coworkers.audience.restricted": row["restricted"]},
                ):
                    await bots[row["agent_id"]].deliver(row)
            except Exception:
                # Chat may be down for a moment: try again later, and give up on a message
                # nobody is waiting for any more. One failure never stops the others.
                log.exception("outbox %s could not be delivered", row["id"])
                too_old = outbox.c.created_at < func.now() - GIVE_UP_AFTER
                await conn.execute(
                    update(outbox)
                    .where(this)
                    .values(
                        retry_at=func.now() + RETRY,
                        delivered_at=case((too_old, func.now())),
                    )
                )
                continue
            await conn.execute(update(outbox).where(this).values(delivered_at=func.now()))
    return len(rows)


async def deliver(pool: Pool, bots: dict[str, Bot]) -> None:
    while True:
        if not await deliver_once(pool, bots):
            await asyncio.sleep(0.5)


class Listeners:
    """Which bots this replica listens for, when several replicas of the surface run.

    Each bot's connection to chat belongs to whoever holds a Postgres session lock named
    after it. The locks live on one connection of their own: when a replica dies, they go
    with it and another replica starts listening within seconds. Delivery needs no such
    care; every replica delivers from the same outbox.
    """

    def __init__(self, database_url: str) -> None:
        self._url = database_url
        self._conn: Conn | None = None

    async def holding(self) -> bool:
        """False once the locks are gone (the connection broke): stop listening, then retake."""
        if self._conn is None:
            return False
        try:
            await self._conn.execute(select(1))
        except SQLAlchemyError:
            with suppress(SQLAlchemyError):
                await self._conn.close()
            self._conn = None
            return False
        return True

    async def take(self, agent_id: str) -> bool:
        if self._conn is None:
            self._conn = await connect_alone(self._url)
        lock = func.pg_try_advisory_lock(func.hashtext(f"bot:{agent_id}"))
        return bool(await self._conn.scalar(select(lock)))

    async def release(self, agent_id: str) -> None:
        if self._conn is not None:
            await self._conn.execute(
                select(func.pg_advisory_unlock(func.hashtext(f"bot:{agent_id}")))
            )


def _with_bots() -> Any:
    return (
        select(
            agents.c.id,
            agents.c.status,
            agents.c.published_version,
            agents.c.bot_user_id,
            bot_credentials.c.token_enc,
            agent_versions.c.manifest,
        )
        .join(bot_credentials, bot_credentials.c.agent_id == agents.c.id)
        .join(
            agent_versions,
            and_(
                agent_versions.c.agent_id == agents.c.id,
                agent_versions.c.version == agents.c.published_version,
            ),
        )
        .where(agents.c.bot_user_id.is_not(None))
    )


async def follow_registry(
    pool: Pool, bots: dict[str, Bot], fernet: Fernet, url: str, listeners: Listeners
) -> None:
    """Keep the set of bots in step with the registry, with no restart.

    A newly published agent starts listening within seconds; a suspended one stops listening
    at once (the kill switch) but can still deliver what its finished runs produced.
    """
    while True:
        if not await listeners.holding():
            for bot in bots.values():
                if bot.listening is not None:
                    bot.listening.cancel()
                    bot.listening = None
        async with pool.begin() as conn:
            known = await fetch_all(conn, _with_bots())
        for agent in known:
            bot = bots.get(agent["id"])
            if bot is None:
                token = fernet.decrypt(bytes(agent["token_enc"])).decode()
                bot = bots[agent["id"]] = Bot(pool, agent, Mattermost(url, token))
            bot.version, bot.manifest = agent["published_version"], agent["manifest"]
            live = agent["status"] == "published"
            if live and bot.listening is None and await listeners.take(bot.agent_id):
                bot.listening = asyncio.create_task(bot.listen())
                log.info("%s is listening (version %s)", bot.agent_id, bot.version)
            elif not live and bot.listening is not None:
                bot.listening.cancel()
                bot.listening = None
                await listeners.release(bot.agent_id)
                log.info("%s stopped listening: %s", bot.agent_id, agent["status"])
        await asyncio.sleep(2)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    telemetry.setup("surface")
    settings = get_settings()
    pool = await open_pool(settings.secret("database_url"))
    await apply_schema(pool)
    fernet = Fernet(settings.secret("secret_key").encode())
    bots: dict[str, Bot] = {}
    log.info("surface up")
    listeners = Listeners(settings.secret("database_url"))
    await asyncio.gather(
        deliver(pool, bots),
        follow_registry(pool, bots, fernet, settings.mattermost_url, listeners),
    )


if __name__ == "__main__":
    asyncio.run(main())
