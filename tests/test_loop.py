"""The loop and gateway together, with a scripted model and a fake connector call."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from joserfc.jwk import ECKey
from psycopg.types.json import Jsonb

from coworkers.agent.gateway import ActionGateway
from coworkers.agent.loop import run_loop
from coworkers.model import Message, ScriptedModel, ToolCall, Turn
from coworkers.policy import PolicyEngine
from coworkers.store import queue
from coworkers.store.db import Pool
from coworkers.sts import TokenIssuer, TokenService

CREATE = ToolCall(
    "c1",
    "tickets.create",
    {"project": "eng", "subject": "Postmortem", "description": "email-delivery outage"},
)
SEARCH = ToolCall("c0", "tickets.search", {"query": "email"})


class FakeSystem:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Mapping[str, Any]]] = []

    async def __call__(
        self, url: str, token: str, tool: str, arguments: Mapping[str, Any]
    ) -> tuple[str, bool]:
        assert token
        self.calls.append((tool, arguments))
        return f"{tool} ok", False


@pytest.fixture
async def gateway(pool: Pool) -> tuple[ActionGateway, FakeSystem]:
    manifest = {
        "audience": "http://t",
        "url": "http://t/mcp",
        "data_class": "internal",
        "read_actions": ["search", "read"],
    }
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO sources (id, owner, manifest) VALUES ('tickets', 'team-it', %s)",
            (Jsonb(manifest),),
        )
        await conn.execute(
            "INSERT INTO grants (agent_id, source_id, requested_by, approved_by) "
            "VALUES ('eng-oncall', 'tickets', 'lee.kowalski', 'sam.owner')"
        )
    issuer = TokenIssuer(ECKey.generate_key("P-256", parameters={"kid": "t"}), "http://sts")
    system = FakeSystem()
    service = TokenService(pool, PolicyEngine.from_dir(Path("policies")), issuer)
    return ActionGateway(pool, service, system), system


async def start_run(pool: Pool) -> UUID:
    run_id = await queue.enqueue(
        pool,
        agent_id="eng-oncall",
        agent_version=1,
        event_key=uuid4().hex,
        principal="lee.kowalski",
        venue={"restricted": False},
        input={},
    )
    assert run_id is not None
    await queue.claim(pool, worker="w", lease_seconds=60)
    return run_id


async def test_read_then_answer(pool: Pool, gateway: tuple[ActionGateway, FakeSystem]) -> None:
    gw, system = gateway
    model = ScriptedModel([Turn(tool_calls=(SEARCH,)), Turn(text="Found it.")])
    result = await run_loop(
        model, gw, await start_run(pool), [Message("user", "any email tickets?")], []
    )
    assert (result.status, result.answer) == ("done", "Found it.")
    assert system.calls == [("search", {"query": "email"})]
    assert "trusted='no'" in result.messages[2].content


async def test_write_suspends_then_resumes_after_approval_and_runs_once(
    pool: Pool, gateway: tuple[ActionGateway, FakeSystem]
) -> None:
    gw, system = gateway
    run_id = await start_run(pool)
    model = ScriptedModel([Turn(tool_calls=(SEARCH, CREATE)), Turn(text="Ticket filed.")])

    first = await run_loop(model, gw, run_id, [Message("user", "open a postmortem")], [])
    assert first.status == "suspended"
    assert [p.call.name for p in first.pending] == ["tickets.create"]
    assert system.calls == [("search", {"query": "email"})]  # the read ran, the write did not

    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE approvals SET decision = 'approved', decided_by = 'lee.kowalski'"
        )
    second = await run_loop(model, gw, run_id, first.messages, [])
    assert (second.status, second.answer) == ("done", "Ticket filed.")

    # A crash-and-retry of the same conversation must not create a second ticket.
    await run_loop(ScriptedModel([Turn(text="again")]), gw, run_id, first.messages, [])
    assert [tool for tool, _ in system.calls].count("create") == 1


async def test_declined_approval_is_reported_to_the_model_not_executed(
    pool: Pool, gateway: tuple[ActionGateway, FakeSystem]
) -> None:
    gw, system = gateway
    run_id = await start_run(pool)
    model = ScriptedModel([Turn(tool_calls=(CREATE,)), Turn(text="Understood, not filed.")])
    first = await run_loop(model, gw, run_id, [Message("user", "open a postmortem")], [])
    async with pool.connection() as conn:
        await conn.execute("UPDATE approvals SET decision = 'denied', decided_by = 'lee.kowalski'")
    second = await run_loop(model, gw, run_id, first.messages, [])
    assert second.status == "done"
    assert "declined by lee.kowalski" in second.messages[-2].content
    assert system.calls == []


async def test_forbidden_action_is_told_to_the_model_as_a_refusal(
    pool: Pool, gateway: tuple[ActionGateway, FakeSystem]
) -> None:
    gw, system = gateway
    delete = ToolCall("c9", "tickets.delete", {"issue_id": 1})
    model = ScriptedModel([Turn(tool_calls=(delete,)), Turn(text="I am not allowed to delete.")])
    result = await run_loop(model, gw, await start_run(pool), [Message("user", "delete #1")], [])
    assert result.status == "done"
    assert "NOT ALLOWED by policy (platform.ceiling.no-delete)" in result.messages[2].content
    assert system.calls == []


async def test_a_model_that_never_stops_is_cut_off(
    pool: Pool, gateway: tuple[ActionGateway, FakeSystem]
) -> None:
    gw, _ = gateway
    spin = ScriptedModel(
        lambda m, t: Turn(tool_calls=(ToolCall(uuid4().hex, "tickets.search", {"query": "x"}),))
    )
    result = await run_loop(
        spin, gw, await start_run(pool), [Message("user", "x")], [], max_steps=3
    )
    assert result.status == "exhausted"


async def test_a_provider_that_repeats_call_ids_does_not_get_an_earlier_result_back(
    pool: Pool, gateway: tuple[ActionGateway, FakeSystem]
) -> None:
    gw, system = gateway
    model = ScriptedModel(
        [
            Turn(tool_calls=(ToolCall("call_0", "tickets.search", {"query": "email"}),)),
            Turn(tool_calls=(ToolCall("call_0", "tickets.search", {"query": "vpn"}),)),
            Turn(text="Two searches."),
        ]
    )
    result = await run_loop(model, gw, await start_run(pool), [Message("user", "x")], [])
    assert result.status == "done"
    assert system.calls == [("search", {"query": "email"}), ("search", {"query": "vpn"})]


async def test_a_run_picked_up_after_a_crash_does_not_repeat_its_write(
    pool: Pool, gateway: tuple[ActionGateway, FakeSystem]
) -> None:
    """With a standing approval nothing stops a second request, so the conversation is saved
    before the action: the next worker finds the call already made, not a blank page."""
    gw, system = gateway
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO grants (agent_id, source_id, action, requested_by, approved_by, "
            "expires_at) VALUES ('eng-oncall', 'tickets', 'tickets.create', 'agent:eng-oncall', "
            "'lee.kowalski', now() + interval '30 days')"
        )
    run_id, saved = await start_run(pool), []

    async def checkpoint(messages: Any) -> None:
        saved[:] = list(messages)

    def dies_after_the_write(messages: Any, tools: Any) -> Turn:
        if messages[-1].role == "tool":
            raise RuntimeError("worker died")
        return Turn(tool_calls=(CREATE,))

    with pytest.raises(RuntimeError):
        await run_loop(
            ScriptedModel(dies_after_the_write),
            gw,
            run_id,
            [Message("user", "file it")],
            [],
            checkpoint=checkpoint,
        )
    assert [tool for tool, _ in system.calls] == ["create"]

    resumed = await run_loop(ScriptedModel([Turn(text="Filed.")]), gw, run_id, saved, [])
    assert (resumed.status, resumed.answer) == ("done", "Filed.")
    assert [tool for tool, _ in system.calls] == ["create"]
