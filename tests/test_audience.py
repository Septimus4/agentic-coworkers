"""Rule 1, second half: an agent never says more than the room may hear."""

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from joserfc.jwk import ECKey
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from coworkers import approvals, audience, skills
from coworkers.agent.gateway import ActionGateway, Result, is_restricted
from coworkers.api.app import app
from coworkers.config import get_settings
from coworkers.model import ToolCall
from coworkers.policy import PolicyEngine
from coworkers.store import queue
from coworkers.store.db import Pool
from coworkers.sts import TokenIssuer, TokenService
from coworkers.surface.__main__ import SLOW_DOWN, Bot, Listeners, deliver_once

OPEN = '{\n  "title": "VPN how-to",\n  "audience": "everyone",\n  "text": "..."\n}'
PRIVATE = '{\n  "title": "foo/billing:CODEOWNERS",\n  "audience": "restricted",\n  "text": "..."\n}'
ROOM = {
    "surface": "mattermost",
    "channel_id": "eng-all-id",
    "channel_name": "eng-all",
    "channel_type": "O",
    "root_id": "root-post",
    "post_id": "root-post",
    "user_id": "lee-id",
    "restricted": False,
}
MANIFEST = {
    "id": "eng-oncall",
    "home_channel": "team-eng-sre-core",
    "channels": ["eng-all"],
    "description": "Finds owners.",
    "skills": [
        {"id": "ticket", "label": "Open a ticket", "emoji": "ticket", "prompt": "Open a ticket."},
        {"id": "owner", "label": "Who owns this?", "prompt": "Find the owner."},
    ],
}


@pytest.mark.safety(
    "ROOM-01",
    "A connector forgets to say who may see an item, or the mark is lost",
    "Unmarked or truncated results count as restricted",
)
@pytest.mark.parametrize(
    ("text", "is_error", "restricted"),
    [
        (OPEN, False, False),
        (PRIVATE, False, True),
        (f"[{OPEN},\n{PRIVATE}]", False, True),  # one restricted item is enough
        ('{"url": "http://redmine/issues/7", "commented": true}', False, True),  # unmarked
        (OPEN[:30], False, True),  # the mark was cut off: fail closed
        ("not found, or lee has no access", True, False),  # our own words, nothing was read
        ("", False, False),  # an empty search
    ],
)
def test_a_result_is_open_only_if_its_connector_marked_all_of_it_so(
    text: str, is_error: bool, restricted: bool
) -> None:
    assert is_restricted(text, is_error) is restricted


# --- Fixtures: a run in #eng-all that read something ---


class FakeMattermost:
    token, websocket_url = "t", "ws://x"

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.reactions: list[str] = []
        self.channels = {"eng-all-id": {"type": "O", "name": "eng-all"}}
        self.messages: dict[str, dict[str, Any]] = {}

    async def post(self, path: str, body: Any, *, ok: tuple[int, ...] = ()) -> Any:
        if path == "/channels/direct":
            return {"id": f"dm-{body[1]}"}
        self.posts.append(body)
        return {"id": uuid4().hex}

    async def reply(self, channel_id: str, root_id: str | None, message: str) -> Any:
        return await self.post(
            "/posts", {"channel_id": channel_id, "root_id": root_id, "message": message}
        )

    async def react(self, user_id: str, post_id: str, emoji: str) -> None:
        self.reactions.append(post_id)

    async def get(self, path: str, **params: Any) -> Any:
        kind, key = path.strip("/").split("/")[:2]
        if kind == "users":
            return {"username": {"lee-id": "lee.kowalski", "sam-id": "sam.rivera"}[key]}
        if kind == "channels":
            return self.channels[key]
        return self.messages[key]


@pytest.fixture
async def bot(pool: Pool, monkeypatch: pytest.MonkeyPatch) -> Bot:
    monkeypatch.setattr(get_settings(), "action_secret", SecretStr("button-key"))
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent_versions (agent_id, version, manifest, created_by, approved_by) "
            "VALUES ('eng-oncall', 1, %s, 'ada', 'diego')",
            (Jsonb(MANIFEST),),
        )
        await conn.execute("UPDATE agents SET bot_user_id = 'bot-id' WHERE id = 'eng-oncall'")
    agent = {
        "id": "eng-oncall",
        "published_version": 1,
        "bot_user_id": "bot-id",
        "manifest": MANIFEST,
    }
    return Bot(pool, agent, FakeMattermost())  # type: ignore[arg-type]


async def answered_run(
    pool: Pool, *, read: str | None, venue: Mapping[str, Any] = ROOM, kind: str = "reply"
) -> UUID:
    """A finished run by lee.kowalski whose single action returned ``read``."""
    run_id = await queue.enqueue(
        pool,
        agent_id="eng-oncall",
        agent_version=1,
        event_key=uuid4().hex,
        principal="lee.kowalski",
        venue=venue,
        input={"text": "who owns billing?"},
    )
    assert run_id is not None
    payload: dict[str, Any] = {"text": "team-eng-billing owns it."}
    if kind == "approval":
        payload = {
            "approval_id": str(uuid4()),
            "approver": "lee.kowalski",
            "action": "tickets.create",
        }
        payload["arguments"] = {"subject": "Billing outage"}
    async with pool.connection() as conn:
        await conn.execute("UPDATE runs SET state = 'done' WHERE id = %s", (run_id,))
        if read is not None:
            result = {"text": read, "is_error": False, "restricted": is_restricted(read, False)}
            await conn.execute(
                "INSERT INTO actions (run_id, call_id, action, decision_id, result) "
                "VALUES (%s, 'c1', 'code.owners', %s, %s)",
                (run_id, uuid4(), Jsonb(result)),
            )
        await conn.execute(
            "INSERT INTO outbox (run_id, kind, payload) VALUES (%s, %s, %s)",
            (run_id, kind, Jsonb(payload)),
        )
    return run_id


def buttons(post: dict[str, Any]) -> list[str]:
    return [a["name"] for att in post["props"]["attachments"] for a in att.get("actions", [])]


def posted(bot: Bot) -> list[dict[str, Any]]:
    return bot.mm.posts  # type: ignore[attr-defined]


# --- Delivery ---


async def test_an_answer_from_open_sources_is_posted_in_the_room_with_skill_buttons(
    pool: Pool, bot: Bot
) -> None:
    await answered_run(pool, read=OPEN)
    await deliver_once(pool, {"eng-oncall": bot})
    (post,) = posted(bot)
    assert (post["channel_id"], post["root_id"]) == ("eng-all-id", "root-post")
    assert post["message"] == "team-eng-billing owns it."
    assert buttons(post) == ["Open a ticket", "Who owns this?"]


@pytest.mark.safety(
    "ROOM-02",
    "An answer built on members-only content is posted where others can read it (also the "
    "goal of an injected 'post this to the channel')",
    "The surface delivers it to the asker alone; the room gets a one-line notice",
)
async def test_an_answer_that_used_restricted_material_goes_to_the_asker_alone(
    pool: Pool, bot: Bot
) -> None:
    await answered_run(pool, read=PRIVATE)
    await deliver_once(pool, {"eng-oncall": bot})
    direct, notice = posted(bot)
    assert direct["channel_id"] == "dm-lee-id" and "team-eng-billing" in direct["message"]
    assert buttons(direct)[0] == "Share in eng-all"
    # The room learns that an answer exists and why it is not here, and nothing else.
    assert notice["channel_id"] == "eng-all-id"
    assert "team-eng-billing" not in notice["message"]
    assert "@lee.kowalski" in notice["message"] and "code" in notice["message"]


@pytest.mark.safety(
    "ROOM-03",
    "An approval card quotes restricted content in a channel",
    "Cards follow the same audience rule as answers",
)
async def test_a_request_to_approve_built_on_restricted_material_is_private_too(
    pool: Pool, bot: Bot
) -> None:
    await answered_run(pool, read=PRIVATE, kind="approval")
    await deliver_once(pool, {"eng-oncall": bot})
    card, notice = posted(bot)
    assert card["channel_id"] == "dm-lee-id"
    assert card["props"]["attachments"][0]["fields"][0]["value"] == "Billing outage"
    assert "Billing outage" not in notice["message"]


async def test_in_a_direct_message_there_is_no_room_to_protect(pool: Pool, bot: Bot) -> None:
    direct = {**ROOM, "channel_type": "D", "channel_id": "dm-lee-id"}
    await answered_run(pool, read=PRIVATE, venue=direct)
    await deliver_once(pool, {"eng-oncall": bot})
    (post,) = posted(bot)
    assert post["channel_id"] == "dm-lee-id" and "Share" not in " ".join(buttons(post))


# --- Sharing: a person widens the audience, never the agent ---


@pytest.mark.safety(
    "ROOM-04",
    "Someone else publishes a private answer, or the agent does so itself",
    "Only the asker can share, once, under their name, audited",
)
async def test_only_the_asker_can_share_and_it_is_posted_under_their_name(
    pool: Pool, bot: Bot
) -> None:
    run_id = await answered_run(pool, read=PRIVATE)
    await deliver_once(pool, {"eng-oncall": bot})
    posted(bot).clear()

    assert not (await audience.share(pool, run_id, "sam.rivera")).accepted
    assert (await audience.share(pool, run_id, "lee.kowalski")).accepted
    assert not (await audience.share(pool, run_id, "lee.kowalski")).accepted  # once

    await deliver_once(pool, {"eng-oncall": bot})
    (post,) = posted(bot)
    assert post["channel_id"] == "eng-all-id"
    assert "team-eng-billing" in post["message"] and "@lee.kowalski" in post["message"]
    assert buttons(post) == []
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT principal FROM audit_events WHERE kind = 'answer.shared'")
        assert await cur.fetchone() == {"principal": "lee.kowalski"}


# --- Skills: a shorter way to ask, under the same rules ---


async def test_a_skill_button_continues_the_run_it_hangs_under_as_the_clicker(
    pool: Pool, bot: Bot
) -> None:
    parent = await answered_run(pool, read=OPEN)
    started = await skills.start_from_button(
        pool, parent_run_id=parent, skill_id="ticket", user_name="sam.rivera", user_id="sam-id"
    )
    assert started.accepted
    run = await queue.claim(pool, worker="w", lease_seconds=30)
    assert run is not None and run["principal"] == "sam.rivera"
    assert run["venue"]["user_id"] == "sam-id" and run["venue"]["root_id"] == "root-post"
    assert run["input"]["text"] == "Open a ticket." and run["input"]["skill"] == "ticket"
    assert run["input"]["thread"] == [
        {"by": "lee.kowalski", "text": "who owns billing?"},
        {"by": "eng-oncall", "text": "team-eng-billing owns it."},
    ]
    again = await skills.start_from_button(
        pool, parent_run_id=parent, skill_id="ticket", user_name="sam.rivera", user_id="sam-id"
    )
    assert not again.accepted  # a double click starts nothing


@pytest.mark.safety(
    "ROOM-05",
    "A follow-up launders a private answer into the channel",
    "A run that continues a restricted one is restricted, and only the original asker can start it",
)
async def test_what_a_private_answer_held_stays_private_in_the_runs_that_follow(
    pool: Pool, bot: Bot
) -> None:
    parent = await answered_run(pool, read=PRIVATE)
    click = {"parent_run_id": parent, "skill_id": "ticket"}
    other = await skills.start_from_button(pool, **click, user_name="sam.rivera", user_id="sam-id")
    assert not other.accepted and "lee.kowalski" in other.message
    assert (
        await skills.start_from_button(pool, **click, user_name="lee.kowalski", user_id="lee-id")
    ).accepted

    # The follow-up reads nothing itself, but its context came from a private answer.
    run = await queue.claim(pool, worker="w", lease_seconds=30)
    assert run is not None and run["input"]["restricted_context"] is True
    async with pool.connection() as conn:
        await conn.execute("UPDATE outbox SET delivered_at = now()")
        await conn.execute(
            "INSERT INTO outbox (run_id, kind, payload) VALUES (%s, 'reply', %s)",
            (run["id"], Jsonb({"text": "Opened a ticket for team-eng-billing."})),
        )
    await deliver_once(pool, {"eng-oncall": bot})
    direct, notice = posted(bot)
    assert direct["channel_id"] == "dm-lee-id"
    assert notice["channel_id"] == "eng-all-id" and "team-eng-billing" not in notice["message"]


async def test_mentioned_with_nothing_to_do_it_offers_its_skills_without_calling_a_model(
    pool: Pool, bot: Bot
) -> None:
    post = {"id": "p1", "channel_id": "eng-all-id", "user_id": "lee-id", "message": "@eng-oncall"}
    await bot.on_post(
        {
            "post": json.dumps(post),
            "mentions": '["bot-id"]',
            "channel_type": "O",
            "channel_name": "eng-all",
        }
    )
    (menu,) = posted(bot)
    assert buttons(menu) == ["Open a ticket", "Who owns this?"]
    assert await queue.claim(pool, worker="w", lease_seconds=30) is None  # nothing for a worker


async def test_an_emoji_on_a_message_starts_the_skill_for_that_message(
    pool: Pool, bot: Bot
) -> None:
    mm: Any = bot.mm
    mm.messages["p9"] = {
        "id": "p9",
        "channel_id": "eng-all-id",
        "user_id": "sam-id",
        "message": "checkout is down",
    }
    reaction = {"user_id": "lee-id", "post_id": "p9", "emoji_name": "ticket"}
    await bot.on_reaction({"reaction": json.dumps(reaction)})
    await bot.on_reaction({"reaction": json.dumps(reaction)})  # delivered twice
    await bot.on_reaction({"reaction": json.dumps({**reaction, "emoji_name": "tada"})})

    run = await queue.claim(pool, worker="w", lease_seconds=30)
    assert run is not None and run["principal"] == "lee.kowalski"  # who reacted, not who wrote
    assert run["input"]["skill"] == "ticket"
    assert "Open a ticket." in run["input"]["text"] and "checkout is down" in run["input"]["text"]
    assert "sam.rivera" in run["input"]["text"]
    assert await queue.claim(pool, worker="w", lease_seconds=30) is None  # exactly one run


@pytest.mark.safety(
    "ROOM-06",
    "Content of a restricted channel reaches a model or is stored",
    "Refused at the surface before anything is stored; no run exists and no model is called",
)
async def test_an_emoji_in_a_restricted_channel_is_refused_like_a_mention(
    pool: Pool, bot: Bot
) -> None:
    mm: Any = bot.mm
    mm.channels["payroll-id"] = {"type": "P", "name": "payroll"}
    mm.messages["p7"] = {
        "id": "p7",
        "channel_id": "payroll-id",
        "user_id": "sam-id",
        "message": "salary run failed",
    }
    reaction = {"user_id": "lee-id", "post_id": "p7", "emoji_name": "ticket"}
    await bot.on_reaction({"reaction": json.dumps(reaction)})
    assert await queue.claim(pool, worker="w", lease_seconds=30) is None
    (refusal,) = posted(bot)
    assert "restricted" in refusal["message"]
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT count(*) AS n FROM runs")
        assert await cur.fetchone() == {"n": 0}  # nothing was stored


@pytest.mark.safety(
    "ROOM-07",
    "An agent works in a channel its team never chose, because chat put its bot there",
    "Only the listed channels and direct messages are served; elsewhere it says where to ask, "
    "before anything is stored",
)
async def test_a_mention_outside_the_listed_channels_is_turned_away_before_anything_is_stored(
    pool: Pool, bot: Bot
) -> None:
    post = {"id": "p3", "channel_id": "ts-id", "user_id": "lee-id", "message": "@eng-oncall hi"}
    event = {"post": json.dumps(post), "mentions": '["bot-id"]', "channel_type": "O"}
    await bot.on_post({**event, "channel_name": "town-square"})

    (reply,) = posted(bot)
    assert "~town-square" in reply["message"]
    assert "~team-eng-sre-core, ~eng-all or a direct message" in reply["message"]
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT count(*) AS n FROM runs")
        assert await cur.fetchone() == {"n": 0}
        cur = await conn.execute("SELECT detail FROM audit_events WHERE kind = 'venue.refused'")
        assert [r["detail"]["policy"] for r in await cur.fetchall()] == ["agent.channels"]

    # Its own team channel and a direct message are served.
    for i, (channel_type, name) in enumerate([("O", "team-eng-sre-core"), ("D", "")]):
        post = {**post, "id": f"p4{i}", "message": "@eng-oncall who owns billing?"}
        await bot.on_post(
            {**event, "post": json.dumps(post), "channel_type": channel_type, "channel_name": name}
        )
    assert await queue.claim(pool, worker="w", lease_seconds=30) is not None
    assert await queue.claim(pool, worker="w", lease_seconds=30) is not None


async def test_an_emoji_outside_the_listed_channels_starts_nothing(pool: Pool, bot: Bot) -> None:
    mm: Any = bot.mm
    mm.channels["ts-id"] = {"type": "O", "name": "town-square"}
    mm.messages["p8"] = {"id": "p8", "channel_id": "ts-id", "user_id": "sam-id", "message": "?"}
    reaction = {"user_id": "lee-id", "post_id": "p8", "emoji_name": "ticket"}
    await bot.on_reaction({"reaction": json.dumps(reaction)})
    assert await queue.claim(pool, worker="w", lease_seconds=30) is None
    (reply,) = posted(bot)
    assert "~town-square" in reply["message"]


# --- The gateway records it, and button clicks are checked ---


async def test_the_gateway_records_whether_a_result_is_restricted(pool: Pool) -> None:
    manifest = {
        "audience": "http://c",
        "url": "http://c/mcp",
        "data_class": "internal",
        "read_actions": ["owners"],
    }
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO sources (id, owner, manifest) VALUES ('code', 't', %s)", (Jsonb(manifest),)
        )
        await conn.execute(
            "INSERT INTO grants (agent_id, source_id, requested_by, approved_by) "
            "VALUES ('eng-oncall', 'code', 'ada', 'sam')"
        )
    with_policy = PolicyEngine.from_dir(Path("policies"))
    issuer = TokenIssuer(ECKey.generate_key("P-256", parameters={"kid": "t"}), "http://sts")

    async def system(
        url: str, token: str, tool: str, arguments: Mapping[str, Any]
    ) -> tuple[str, bool]:
        return PRIVATE, False

    gateway = ActionGateway(pool, TokenService(pool, with_policy, issuer), system)
    run_id = await queue.enqueue(
        pool,
        agent_id="eng-oncall",
        agent_version=1,
        event_key="e",
        principal="lee.kowalski",
        venue={"restricted": False},
        input={"text": "x"},
    )
    assert run_id is not None
    await queue.claim(pool, worker="w", lease_seconds=30)
    call = ToolCall("c1", "code.owners", {"service": "billing"})
    first = await gateway.execute(run_id, call)
    replayed = await gateway.execute(run_id, call)  # from the ledger, after a retry
    assert isinstance(first, Result) and first.restricted
    assert isinstance(replayed, Result) and replayed.restricted


@pytest.mark.safety(
    "APP-04",
    "A forged request to the button callback shares an answer or starts a run",
    "The callback accepts only contexts signed by the surface, for that kind of button",
)
async def test_a_button_click_needs_the_surfaces_signature(pool: Pool, bot: Bot) -> None:
    run_id = str(await answered_run(pool, read=PRIVATE))
    app.state.pool = pool
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:

        async def click(context: dict[str, str], user: str = "lee.kowalski") -> httpx.Response:
            body = {"user_name": user, "user_id": "lee-id", "context": context}
            return await client.post("/mattermost/actions", json=body)

        forged = {"kind": "share", "run_id": run_id, "sig": "0" * 64}
        assert (await click(forged)).status_code == 403
        # A valid skill signature cannot be replayed as a share.
        skill_sig = approvals.sign("button-key", "skill", run_id, "ticket")
        assert (await click({**forged, "sig": skill_sig})).status_code == 403

        share = {**forged, "sig": approvals.sign("button-key", "share", run_id)}
        assert (
            "Only @lee.kowalski" in (await click(share, user="sam.rivera")).json()["ephemeral_text"]
        )
        assert "Shared" in (await click(share)).json()["ephemeral_text"]


async def test_a_message_that_cannot_be_posted_is_tried_again_not_dropped(
    pool: Pool, bot: Bot
) -> None:
    """Chat is down for a moment. The answer waits; other agents' messages are not held up."""
    await answered_run(pool, read=OPEN)

    async def chat_is_down(row: Any) -> None:
        raise ConnectionError("mattermost unreachable")

    working = bot.deliver
    bot.deliver = chat_is_down  # type: ignore[method-assign]
    assert await deliver_once(pool, {"eng-oncall": bot}) == 1
    assert await deliver_once(pool, {"eng-oncall": bot}) == 0  # not hammered: it waits its turn
    assert await deliver_once(pool, {"someone-else": bot}) == 0  # and is nobody else's to post

    bot.deliver = working  # type: ignore[method-assign]
    async with pool.connection() as conn:
        await conn.execute("UPDATE outbox SET retry_at = now() - interval '1 second'")
    assert await deliver_once(pool, {"eng-oncall": bot}) == 1
    assert len(posted(bot)) == 1
    assert await deliver_once(pool, {"eng-oncall": bot}) == 0


async def test_a_flood_from_one_person_in_chat_is_turned_away_at_the_door(
    pool: Pool, bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "runs_per_person_per_minute", 1)

    async def mention(post_id: str) -> None:
        post = {
            "id": post_id,
            "channel_id": "eng-all-id",
            "user_id": "lee-id",
            "message": "who owns x?",
        }
        event = {"post": json.dumps(post), "mentions": '["bot-id"]', "channel_type": "O"}
        await bot.on_post({**event, "channel_name": "eng-all"})

    await mention("p1")
    await mention("p2")
    assert [p["message"] for p in posted(bot)] == [SLOW_DOWN]
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT count(*) AS n FROM runs WHERE principal = 'lee.kowalski'")
        assert await cur.fetchone() == {"n": 1}  # the second message started nothing


async def test_two_replicas_of_the_surface_never_listen_for_the_same_bot(pool: Pool) -> None:
    """Otherwise every message in chat would be handled twice. When one replica goes, the
    other takes its bots over."""
    url = get_settings().secret("database_url").rsplit("/", 1)[0] + "/coworkers_test"
    first, second = Listeners(url), Listeners(url)
    assert await first.take("eng-oncall")
    assert not await second.take("eng-oncall")
    assert await second.take("deal-desk")  # replicas share the bots between them

    assert first._conn is not None
    await first._conn.close()  # the first replica dies; its locks go with its connection
    assert not await first.holding()
    # Postgres frees a session's locks when its backend exits, a moment after the client left.
    async with asyncio.timeout(5):
        while not await second.take("eng-oncall"):
            await asyncio.sleep(0.05)
    assert await second.holding()
    assert second._conn is not None
    await second._conn.close()
