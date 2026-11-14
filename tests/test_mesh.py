"""The mesh: consulting another agent cannot widen access, act, loop or run away."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from joserfc.jwk import ECKey
from psycopg.types.json import Jsonb

from coworkers import mesh, worker
from coworkers.agent.gateway import ActionGateway
from coworkers.config import get_settings
from coworkers.mesh import Delegated
from coworkers.model import ScriptedModel, ToolCall, Turn
from coworkers.policy import Effect, PolicyEngine, Request
from coworkers.store import queue
from coworkers.store.db import Pool
from coworkers.sts import Denied, Granted, TokenIssuer, TokenService, TokenVerifier

POLICIES = Path("policies")
OK = {
    "venue_restricted": False,
    "data_class": "internal",
    "agent_active": True,
    "grant_active": True,
    "delegated": False,
    "writes": False,
    "callee_active": True,
    "delegation_depth": 0,
    "delegation_cycle": False,
    "delegations_used": 0,
}
PLAYBOOK = (
    '{\n  "title": "Contract Playbook",\n  "audience": "everyone",\n  "text": "15%: VP Sales"\n}'
)
LEDGER = '{\n  "title": "foo/ledger:README",\n  "audience": "restricted",\n  "text": "internal"\n}'
ASK_DEAL_DESK = ToolCall("ask1", "agents.ask", {"agent": "deal-desk", "question": "15% off?"})


@pytest.fixture(scope="module")
def engine() -> PolicyEngine:
    return PolicyEngine.from_dir(POLICIES)


# --- Policy ---


@pytest.mark.parametrize(
    ("context", "policy"),
    [
        ({"delegation_depth": 2}, "platform.mesh.depth"),
        ({"delegation_cycle": True}, "platform.mesh.no-cycle"),
        ({"delegations_used": 4}, "platform.mesh.budget"),
        ({"callee_active": False}, "platform.mesh.callee-not-live"),
        ({"venue_restricted": True}, "platform.floor.restricted-venue"),
        ({"agent_active": False}, "platform.floor.agent-not-active"),
    ],
)
def test_asking_an_agent_is_bounded(engine: PolicyEngine, context: dict, policy: str) -> None:
    ask = Request(agent="foo", action="agents.ask", context={**OK, **context})
    assert (
        engine.decide(Request(agent="foo", action="agents.ask", context=OK)).effect is Effect.ALLOW
    )
    decision = engine.decide(ask)
    assert decision.effect is Effect.DENY and policy in decision.policies


@pytest.mark.safety(
    "MESH-02",
    "A change is made through a middleman so nobody is accountable for it",
    "A consulted agent is read-only, whatever its team permits or anyone approved",
)
def test_a_consulted_agent_reads_but_never_acts_whatever_anyone_approves() -> None:
    permissive = PolicyEngine(
        "\n".join(f.read_text() for f in POLICIES.glob("*.cedar"))
        + '@id("team.everything")\npermit (principal, action, resource);\n'
    )
    consulted = {**OK, "delegated": True}
    read = Request(agent="it-helpdesk", action="tickets.search", context=consulted)
    write = Request(
        agent="it-helpdesk", action="tickets.create", context={**consulted, "writes": True}
    )
    assert permissive.decide(read).effect is Effect.ALLOW
    for approved, standing in ((False, False), (True, False), (False, True)):
        decision = permissive.decide(write, approved=approved, standing=standing)
        assert decision.effect is Effect.DENY
        assert "platform.mesh.consulted-agents-read-only" in decision.policies


def test_a_caller_that_forgets_the_mesh_facts_is_denied(engine: PolicyEngine) -> None:
    bare = {k: OK[k] for k in ("venue_restricted", "data_class", "agent_active", "grant_active")}
    assert (
        engine.decide(Request(agent="foo", action="agents.ask", context=bare)).effect is Effect.DENY
    )


# --- Two agents, end to end ---


class Systems:
    """The connectors, faked: the wiki is open to all staff, the code source is not."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(
        self, url: str, token: str, tool: str, arguments: Mapping[str, Any]
    ) -> tuple[str, bool]:
        self.calls.append(f"{url.split('/')[2]}.{tool}")
        self.token = token
        return (LEDGER if "code" in url else PLAYBOOK), False


@pytest.fixture
async def world(pool: Pool) -> tuple[TokenService, TokenIssuer, Systems]:
    """Front door ``foo`` (no sources) and ``deal-desk`` (wiki, tickets, code)."""
    async with pool.connection() as conn:
        for agent, team in (
            ("foo", "team-eng-internal-tools"),
            ("deal-desk", "team-deal-desk-team"),
        ):
            await conn.execute(
                "INSERT INTO agents (id, home_channel, sponsor, status, published_version) "
                "VALUES (%s, %s, 'sam', 'published', 1)",
                (agent, team),
            )
        for agent in ("foo", "deal-desk", "eng-oncall"):
            manifest = {"id": agent, "home_channel": "t", "description": f"{agent} answers"}
            await conn.execute(
                "INSERT INTO agent_versions (agent_id, version, manifest, created_by) "
                "VALUES (%s, 1, %s, 'sam')",
                (agent, Jsonb(manifest)),
            )
        for source in ("wiki", "tickets", "code"):
            manifest = {
                "audience": f"http://{source}",
                "url": f"http://{source}/mcp",
                "data_class": "internal",
                "read_actions": ["search", "read"],
                "tools": [{"name": "search", "description": "Search", "parameters": {}}],
            }
            await conn.execute(
                "INSERT INTO sources (id, owner, manifest) VALUES (%s, 'team-it', %s)",
                (source, Jsonb(manifest)),
            )
            await conn.execute(
                "INSERT INTO grants (agent_id, source_id, requested_by, approved_by) "
                "VALUES ('deal-desk', %s, 'sam', 'kim')",
                (source,),
            )
    issuer = TokenIssuer(ECKey.generate_key("P-256", parameters={"kid": "t"}), "http://sts")
    return TokenService(pool, PolicyEngine.from_dir(POLICIES), issuer), issuer, Systems()


async def ask(pool: Pool, agent: str = "foo") -> UUID:
    run_id = await queue.enqueue(
        pool,
        agent_id=agent,
        agent_version=1,
        event_key=uuid4().hex,
        principal="lee.kowalski",
        venue={"surface": "mattermost", "channel_name": "sales", "restricted": False},
        input={"text": "customer wants 15% off"},
    )
    assert run_id is not None
    return run_id


async def work(pool: Pool, service: TokenService, systems: Systems, *turns: Turn) -> dict[str, Any]:
    """One worker takes the next run and handles it with a model that says ``turns``."""
    run = await queue.claim(pool, worker=worker.WORKER, lease_seconds=30)
    assert run is not None
    gateway = ActionGateway(pool, service, systems)
    model = ScriptedModel(list(turns))
    await worker.handle(pool, get_settings(), lambda _: model, gateway, run)
    return run


async def state(pool: Pool, run_id: UUID) -> str:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT state FROM runs WHERE id = %s", (run_id,))
        row = await cur.fetchone()
    assert row is not None
    return row["state"]


@pytest.mark.safety(
    "MESH-01",
    "An agent gains access by asking a better-connected agent (confused deputy)",
    "The consulted agent acts for the same person: the token subject stays the human and the "
    "callers are recorded in the actor chain",
)
async def test_one_agent_consults_another_for_the_same_person(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems]
) -> None:
    service, issuer, systems = world
    parent = await ask(pool)

    # The front door decides this is the deal desk's question, and parks.
    run = await work(pool, service, systems, Turn(tool_calls=(ASK_DEAL_DESK,)))
    assert run["id"] == parent and await state(pool, parent) == "waiting_agent"
    assert [t.name for t in await worker.tools_for(pool, run, {})] == ["agents.ask"]

    # The deal desk runs as a run of its own: for lee, with the front door on record.
    search = ToolCall("s1", "wiki.search", {"query": "discount"})
    child = await work(
        pool, service, systems, Turn(tool_calls=(search,)), Turn(text="15% needs the VP Sales.")
    )
    assert (child["agent_id"], child["principal"]) == ("deal-desk", "lee.kowalski")
    assert child["actor_chain"] == ["agent:foo"]
    claims = TokenVerifier(issuer.jwks(), issuer="http://sts", audience="http://wiki").verify(
        systems.token
    )
    assert (claims.subject, claims.agent) == ("lee.kowalski", "agent:deal-desk")
    assert claims.actors == ("agent:deal-desk", "agent:foo")

    # Its answer lands in the asker's ledger and wakes it; nothing went to chat for the child.
    assert await state(pool, parent) == "queued"
    await work(pool, service, systems, Turn(text="The deal desk says: 15% needs the VP Sales."))
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT r.agent_id, o.payload->>'text' AS text "
            "FROM outbox o JOIN runs r ON r.id = o.run_id"
        )
        delivered = await cur.fetchall()
        cur = await conn.execute(
            "SELECT result FROM actions WHERE run_id = %s AND action = 'agents.ask'", (parent,)
        )
        ledger = await cur.fetchone()
    assert delivered == [{"agent_id": "foo", "text": "The deal desk says: 15% needs the VP Sales."}]
    assert ledger is not None and ledger["result"]["restricted"] is False
    assert json.loads(ledger["result"]["text"])["answer"] == "15% needs the VP Sales."


@pytest.mark.safety(
    "MESH-04",
    "Restricted content is laundered through another agent into a public answer",
    "The consulted agent's answer carries its audience, which the asking run inherits",
)
async def test_what_the_consulted_agent_read_decides_who_hears_the_askers_answer(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems]
) -> None:
    service, _, systems = world
    parent = await ask(pool)
    await work(pool, service, systems, Turn(tool_calls=(ASK_DEAL_DESK,)))
    code = ToolCall("s1", "code.search", {"query": "ledger"})
    await work(pool, service, systems, Turn(tool_calls=(code,)), Turn(text="From the ledger repo."))
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"SELECT {mesh.RESTRICTED_RUN} AS restricted FROM runs r WHERE r.id = %s",  # noqa: S608
            (parent,),
        )
        assert await cur.fetchone() == {"restricted": True}  # the front door read nothing itself


async def test_a_consulted_agent_cannot_be_used_to_make_a_change(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems]
) -> None:
    service, _, systems = world
    await ask(pool)
    await work(pool, service, systems, Turn(tool_calls=(ASK_DEAL_DESK,)))
    child = await queue.claim(pool, worker="w", lease_seconds=30)
    assert child is not None
    create = {"project": "eng", "subject": "x", "description": "y"}
    refused = await service.request(child["id"], "c1", "tickets.create", create)
    assert isinstance(refused, Denied)
    assert "platform.mesh.consulted-agents-read-only" in refused.reason
    assert isinstance(
        await service.request(child["id"], "c2", "wiki.search", {"query": "x"}), Granted
    )
    assert systems.calls == []  # and nothing reached a system for the refused call


@pytest.mark.safety(
    "MESH-03",
    "Agents consult each other in a loop or an ever deeper chain",
    "Depth 2, no agent twice in a chain, and unknown or suspended agents cannot be consulted",
)
async def test_chains_are_short_and_cannot_loop(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems]
) -> None:
    service, _, systems = world
    await ask(pool)
    await work(pool, service, systems, Turn(tool_calls=(ASK_DEAL_DESK,)))
    child = await queue.claim(pool, worker="w", lease_seconds=30)
    assert child is not None

    back = await service.request(child["id"], "c1", "agents.ask", {"agent": "foo", "question": "?"})
    assert isinstance(back, Denied) and "platform.mesh.no-cycle" in back.reason
    itself = {"agent": "deal-desk", "question": "?"}
    assert isinstance(await service.request(child["id"], "c2", "agents.ask", itself), Denied)
    nobody = {"agent": "no-such-agent", "question": "?"}
    unknown = await service.request(child["id"], "c3", "agents.ask", nobody)
    assert isinstance(unknown, Denied) and "platform.mesh.callee-not-live" in unknown.reason

    # One level deeper is allowed; from there, no further.
    onward = {"agent": "eng-oncall", "question": "who owns ledger?"}
    grandchild = await service.request(child["id"], "c4", "agents.ask", onward)
    assert isinstance(grandchild, Delegated)
    async with pool.connection() as conn:
        await conn.execute("UPDATE runs SET state = 'running' WHERE id = %s", (grandchild.run_id,))
        cur = await conn.execute("SELECT * FROM runs WHERE id = %s", (grandchild.run_id,))
        deepest = await cur.fetchone()
    assert deepest is not None and deepest["actor_chain"] == ["agent:deal-desk", "agent:foo"]
    assert "agents.ask" not in [t.name for t in await worker.tools_for(pool, deepest, {})]
    too_deep = await service.request(UUID(grandchild.run_id), "c5", "agents.ask", itself)
    assert isinstance(too_deep, Denied) and "platform.mesh.depth" in too_deep.reason


async def test_asking_twice_for_the_same_call_starts_one_run(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems]
) -> None:
    service, _, _ = world
    parent = await ask(pool)
    await queue.claim(pool, worker="w", lease_seconds=30)
    first = await service.request(parent, "ask1", "agents.ask", dict(ASK_DEAL_DESK.arguments))
    again = await service.request(parent, "ask1", "agents.ask", dict(ASK_DEAL_DESK.arguments))
    assert isinstance(first, Delegated) and first == again


async def test_an_answer_that_arrives_while_the_asker_is_parking_is_not_lost(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems]
) -> None:
    service, _, systems = world
    parent = await ask(pool)
    asker = await queue.claim(pool, worker="asker", lease_seconds=30)
    assert asker is not None
    assert isinstance(
        await service.request(parent, "ask1", "agents.ask", dict(ASK_DEAL_DESK.arguments)),
        Delegated,
    )
    # The consulted agent finishes before the asker has parked.
    await work(pool, service, systems, Turn(text="Quick answer."))
    assert await state(pool, parent) == "running"
    await queue.suspend(pool, parent, worker="asker", on_agent=True)
    assert await state(pool, parent) == "queued"  # straight back on the queue, not stuck waiting


# --- The directory: shown in part, searched for the rest ---


async def many_agents(pool: Pool) -> None:
    """Thirty more live teams' agents, two of which matter below; and some that are not live."""
    teams = {f"team-{n:02}": f"Questions for team {n}" for n in range(30)}
    teams |= {
        "payroll-help": "Payslips, expenses and payroll deadlines",
        "vpn-help": "VPN access, laptops and accounts",
        "vpn-draft": "VPN access, not published yet",
        "vpn-old": "VPN access, suspended",
    }
    async with pool.connection() as conn:
        for agent, description in teams.items():
            status = {"vpn-draft": "draft", "vpn-old": "suspended"}.get(agent, "published")
            await conn.execute(
                "INSERT INTO agents (id, home_channel, sponsor, status, published_version) "
                "VALUES (%s, %s, 'sam', %s, 1)",
                (agent, f"team-{agent}", status),
            )
            await conn.execute(
                "INSERT INTO agent_versions (agent_id, version, manifest, created_by) "
                "VALUES (%s, 1, %s, 'sam')",
                (agent, Jsonb({"id": agent, "home_channel": "t", "description": description})),
            )


async def test_an_agent_is_shown_the_agents_that_fit_the_question_and_finds_the_rest(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems]
) -> None:
    service, _, systems = world
    await many_agents(pool)
    parent = await queue.enqueue(
        pool,
        agent_id="foo",
        agent_version=1,
        event_key=uuid4().hex,
        principal="lee.kowalski",
        venue={"surface": "mattermost", "channel_name": "town-square", "restricted": False},
        input={"text": "When is the payroll deadline, and how do I get VPN access?"},
    )
    assert parent is not None
    find = ToolCall("f1", "agents.find", {"query": "laptop accounts"})
    ask_vpn = ToolCall("a1", "agents.ask", {"agent": "vpn-help", "question": "VPN access?"})
    run = await work(pool, service, systems, Turn(tool_calls=(find,)), Turn(tool_calls=(ask_vpn,)))

    # The model is told about eight of the 34, the ones that fit the question first.
    ask_tool, find_tool = await worker.tools_for(pool, run, {})
    assert (ask_tool.name, find_tool.name) == ("agents.ask", "agents.find")
    listed = [line.split(" ")[1] for line in ask_tool.description.splitlines() if line[:2] == "- "]
    assert len(listed) == mesh.SHOWN and set(listed[:2]) == {"payroll-help", "vpn-help"}
    assert "There are 34 agents" in ask_tool.description
    assert "enum" not in ask_tool.parameters["properties"]["agent"]
    assert not {"foo", "vpn-draft", "vpn-old"} & set(listed)

    # Searching is an action like any other: decided, recorded, and its result kept.
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT detail->>'action' AS action, detail->>'effect' AS effect FROM audit_events "
            "WHERE run_id = %s AND kind = 'decision' ORDER BY seq",
            (parent,),
        )
        assert [(d["action"], d["effect"]) for d in await cur.fetchall()] == [
            ("agents.find", "allow"),
            ("agents.ask", "allow"),
        ]
        cur = await conn.execute(
            "SELECT result FROM actions WHERE run_id = %s AND action = 'agents.find'", (parent,)
        )
        found = await cur.fetchone()
    assert found is not None and found["result"]["restricted"] is False
    assert [a["agent"] for a in json.loads(found["result"]["text"])["agents"]] == ["vpn-help"]
    assert await state(pool, parent) == "waiting_agent"  # and the one it found was consulted


async def test_the_directory_search_finds_only_live_agents_and_says_when_nothing_matches(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems], engine: PolicyEngine
) -> None:
    service, _, _ = world
    await many_agents(pool)
    parent = await ask(pool)
    await queue.claim(pool, worker="w", lease_seconds=30)

    async def search(call_id: str, query: str) -> dict[str, Any]:
        allowed = await service.request(parent, call_id, "agents.find", {"query": query})
        assert isinstance(allowed, mesh.Found)
        return json.loads(await mesh.search(pool, parent, query, None))

    vpn = await search("f1", "VPN")
    assert [a["agent"] for a in vpn["agents"]] == ["vpn-help"]  # not the draft, not the suspended
    assert (vpn["searched"], vpn["audience"]) == (34, "everyone")
    assert len((await search("f2", "team questions"))["agents"]) == mesh.SHOWN
    nothing = await search("f3", "the of and")
    assert nothing["agents"] == [] and "No agent matches" in nothing["note"]
    assert (await search("f4", "front door foo"))["agents"] == []  # never the agent itself

    # The platform's floors hold for it as for any action.
    floor = engine.decide(
        Request(agent="foo", action="agents.find", context={**OK, "venue_restricted": True})
    )
    assert floor.effect is Effect.DENY and "platform.floor.restricted-venue" in floor.policies


# --- Asking back ---


@pytest.mark.safety(
    "MESH-05",
    "A consulted agent's question back carries what it read into a room, or lets agents keep "
    "each other busy with questions",
    "A question back ends the consulted run and is handed over like an answer, with the "
    "audience of what was read; answering it is a new consultation under the same cap",
)
async def test_a_consulted_agent_may_ask_one_thing_back_instead_of_answering(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems]
) -> None:
    service, _, systems = world
    parent = await ask(pool)
    await work(pool, service, systems, Turn(tool_calls=(ASK_DEAL_DESK,)))

    # The deal desk reads something restricted, then needs a fact only the asker has.
    code = ToolCall("s1", "code.search", {"query": "discounts"})
    child = await work(
        pool,
        service,
        systems,
        Turn(tool_calls=(code,)),
        Turn(text="QUESTION: Which region is the customer in?"),
    )
    prompt = worker.first_messages({"id": "deal-desk", "home_channel": "t"}, child)[1].content
    assert "starts with QUESTION:" in prompt
    assert await state(pool, child["id"]) == "done"  # nothing is left waiting half-done
    assert await state(pool, parent) == "queued"
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT result FROM actions WHERE run_id = %s AND action = 'agents.ask'", (parent,)
        )
        ledger = await cur.fetchone()
        cur = await conn.execute(
            "SELECT detail FROM audit_events WHERE run_id = %s AND kind = 'action.executed'",
            (parent,),
        )
        executed = await cur.fetchone()
    assert ledger is not None and executed is not None
    handed = json.loads(ledger["result"]["text"])
    assert handed["question"] == "Which region is the customer in?" and "answer" not in handed
    assert "consult deal-desk again" in handed["note"]
    assert (handed["audience"], ledger["result"]["restricted"]) == ("restricted", True)
    assert executed["detail"]["asked_back"] is True

    # The front door knows the region from the thread, and consults again: a second
    # consultation of the four a request may make, with the fact in the question.
    again = ToolCall(
        "ask2", "agents.ask", {"agent": "deal-desk", "question": "15% off, customer in EMEA?"}
    )
    await work(pool, service, systems, Turn(tool_calls=(again,)))
    second = await work(pool, service, systems, Turn(text="In EMEA: the VP Sales."))
    assert second["input"]["text"] == "15% off, customer in EMEA?"
    assert second["id"] != child["id"]
    await work(pool, service, systems, Turn(text="From deal-desk: the VP Sales."))
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT count(*) AS n FROM runs WHERE venue->>'root_run' = %s", (str(parent),)
        )
        assert await cur.fetchone() == {"n": 2}
    assert await state(pool, parent) == "done"


# --- Found by meaning as well as by words ---


class Meanings:
    """A stand-in embedding model: one dimension per subject, counting the words that belong
    to it. Enough to tell "payslip" is about pay and "internal sites" about the network."""

    SUBJECTS = (
        ("vpn", "remote", "internal sites", "network", "laptop"),
        ("payroll", "payslip", "salary", "wage", "expenses"),
        ("team", "question"),
    )

    def __init__(self, name: str = "meanings") -> None:
        self.name, self.calls, self.down = name, [], False

    async def embed(self, texts: Any) -> list[list[float]]:
        if self.down:
            raise RuntimeError("the provider does not answer")
        self.calls.append(list(texts))
        return [
            [float(sum(word in text.lower() for word in words)) for words in self.SUBJECTS] + [0.1]
            for text in texts
        ]


async def asked(pool: Pool, text: str) -> dict[str, Any]:
    await queue.enqueue(
        pool,
        agent_id="foo",
        agent_version=1,
        event_key=uuid4().hex,
        principal="lee.kowalski",
        venue={"surface": "mattermost", "channel_name": "town-square", "restricted": False},
        input={"text": text},
    )
    run = await queue.claim(pool, worker="w", lease_seconds=30)
    assert run is not None
    return run


def shown(tools: list[Any]) -> list[str]:
    return [line.split(" ")[1] for line in tools[0].description.splitlines() if line[:2] == "- "]


async def test_an_agent_is_found_by_meaning_when_no_word_matches(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems]
) -> None:
    await many_agents(pool)
    model = Meanings()
    run = await asked(pool, "My home wifi works but I cannot reach internal sites remotely")

    # No word of the question is in "VPN access, laptops and accounts".
    assert "vpn-help" not in shown(await worker.tools_for(pool, run, {}))
    assert shown(await worker.tools_for(pool, run, {}, model))[0] == "vpn-help"

    async def find(query: str) -> dict[str, Any]:
        return json.loads(await mesh.search(pool, run["id"], query, model))

    pay = await find("my salary slip is wrong")
    assert pay["agents"][0]["agent"] == "payroll-help" and "closest first" in pay["note"]
    assert len(pay["agents"]) == mesh.SHOWN and pay["searched"] == 34
    # As close in meaning to two agents, and a word of one: found both ways comes first.
    both = [a["agent"] for a in (await find("payslips network"))["agents"]]
    assert both[:2] == ["payroll-help", "vpn-help"]
    listed = {a["agent"] for a in (await find("vpn"))["agents"]}
    assert "vpn-help" in listed and not listed & {"foo", "vpn-draft", "vpn-old"}


async def test_the_index_keeps_itself_and_search_survives_without_it(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems]
) -> None:
    await many_agents(pool)
    model = Meanings()
    run = await asked(pool, "I cannot reach internal sites remotely")

    async def first(embedder: Any) -> str:
        return shown(await worker.tools_for(pool, run, {}, embedder))[0]

    async def indexed() -> list[dict[str, Any]]:
        async with pool.connection() as conn:
            cur = await conn.execute("SELECT agent_id, version, model FROM agent_index")
            return await cur.fetchall()

    # The first search embeds every live agent with the question, in one call; the next, only
    # the question.
    assert await first(model) == "vpn-help"
    assert len(model.calls[0]) == 35 + 1 and len(await indexed()) == 35
    assert "vpn-help\nVPN access, laptops and accounts" in model.calls[0]
    assert await first(model) == "vpn-help" and model.calls[1] == [run["input"]["text"]]

    # A new version of one agent: only that one is embedded again.
    async with pool.connection() as conn:
        manifest = {"id": "vpn-help", "home_channel": "t", "description": "Printers and badges"}
        await conn.execute(
            "INSERT INTO agent_versions (agent_id, version, manifest, created_by) "
            "VALUES ('vpn-help', 2, %s, 'sam')",
            (Jsonb(manifest),),
        )
        await conn.execute("UPDATE agents SET published_version = 2 WHERE id = 'vpn-help'")
    await first(model)
    assert model.calls[2] == ["vpn-help\nPrinters and badges", run["input"]["text"]]
    assert {"agent_id": "vpn-help", "version": 2, "model": "meanings"} in await indexed()

    # Another embedding model: its vectors replace the old ones, which are never compared.
    other = Meanings("another-model")
    await first(other)
    assert len(other.calls[0]) == 36 and {row["model"] for row in await indexed()} == {other.name}

    # The provider does not answer: the run goes on, matching by words.
    model.down = True
    found = json.loads(await mesh.search(pool, run["id"], "payroll deadline", model))
    assert [a["agent"] for a in found["agents"]] == ["payroll-help"]


async def test_a_small_directory_is_shown_whole_and_nothing_is_embedded(
    pool: Pool, world: tuple[TokenService, TokenIssuer, Systems]
) -> None:
    model = Meanings()
    run = await asked(pool, "I cannot reach internal sites remotely")
    tools = await worker.tools_for(pool, run, {}, model)
    assert [t.name for t in tools] == ["agents.ask"] and shown(tools) == ["deal-desk", "eng-oncall"]
    assert model.calls == []


async def test_an_agent_is_found_by_its_name_purpose_skills_and_test_questions(pool: Pool) -> None:
    manifest = {
        "display_name": "Eng on-call",
        "description": "Who owns what",
        "skills": [{"id": "ticket", "label": "Open a ticket", "prompt": "long instructions"}],
        "checks": [{"ask": "who owns billing?", "expect": ["uses code.owners"]}],
        "instructions": "never part of the directory",
    }
    assert mesh.found_by("eng-oncall", manifest) == (
        "Eng on-call\nWho owns what\nOpen a ticket\nwho owns billing?"
    )
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT cosine('{1,0}', '{2,0}') AS same, cosine('{1,0}', '{0,3}') AS apart, "
            "cosine('{0,0}', '{1,1}') AS nothing"
        )
        assert await cur.fetchone() == {"same": 1.0, "apart": 0.0, "nothing": None}
