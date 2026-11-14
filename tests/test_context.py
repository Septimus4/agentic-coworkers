"""The context budget: a run reads what it needs, and each model call sees what fits."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from joserfc.jwk import ECKey
from psycopg.types.json import Jsonb

from coworkers.agent import context
from coworkers.agent.gateway import ActionGateway
from coworkers.agent.loop import run_loop
from coworkers.audience import RESTRICTED_RUN
from coworkers.model import Message, ScriptedModel, ToolCall, Turn, Usage
from coworkers.policy import PolicyEngine
from coworkers.store import queue
from coworkers.store.db import Pool
from coworkers.sts import TokenIssuer, TokenService

PAGE = {
    "title": "Contract Playbook",
    "url": "http://wiki/books/sales/page/contract-playbook",
    "updated_at": "2026-03-02",
    "audience": "restricted",
    "text": "Discounts above 10% need the VP of Sales. " * 150,
}


def read(call_id: str, item: Any = PAGE) -> list[Message]:
    """One step of a run: the model asks for a page, and the page comes back."""
    call = ToolCall(call_id, "wiki.read", {"page_id": 7})
    body = item if isinstance(item, str) else json.dumps(item, indent=2)
    return [
        Message("assistant", tool_calls=(call,)),
        Message("tool", context.result("wiki.read", body), tool_call_id=call_id),
    ]


def conversation(*steps: list[Message]) -> list[Message]:
    start = [Message("system", "You are an agent."), Message("user", "who approves discounts?")]
    return start + [message for step in steps for message in step]


# --- Clearing one result ---


def test_a_cleared_result_keeps_what_is_needed_to_cite_it_and_read_it_again() -> None:
    result = read("c1")[1]
    cleared = context.cleared(result)
    assert cleared is not None and len(cleared.content) < len(result.content) / 10
    for kept in (PAGE["title"], PAGE["url"], PAGE["updated_at"], '"audience": "restricted"'):
        assert kept in cleared.content
    assert "Call wiki.read again" in cleared.content
    assert cleared.tool_call_id == "c1"
    assert context.cleared(cleared) is None  # nothing more to take


def test_refusals_errors_and_small_results_are_left_alone() -> None:
    for content in (
        "NOT ALLOWED by policy (platform.ceiling.no-delete). Do not retry; tell the user.",
        "ERROR: The wiki system could not be reached.",
        context.result("wiki.search", json.dumps([{"title": "Runbook", "audience": "everyone"}])),
    ):
        assert context.cleared(Message("tool", content, tool_call_id="c")) is None


def test_what_a_consulted_agent_answered_is_never_cleared() -> None:
    answer = json.dumps({"agent": "deal-desk", "answer": "VP approval. " * 100})
    message = Message("tool", context.result("agents.ask", answer), tool_call_id="c")
    assert context.cleared(message) is None
    history = conversation(read("c1"), [Message("assistant"), message], read("c2"))
    fitted, count = context.fit(history, 100)
    assert count == 1 and message in fitted


def test_a_result_that_is_not_json_keeps_only_its_beginning() -> None:
    cleared = context.cleared(read("c1", "plain text " * 500)[1])
    assert cleared is not None and len(cleared.content) < 500
    assert "plain text plain text" in cleared.content


values = st.recursive(
    st.one_of(st.text(max_size=400), st.integers(), st.none()),
    lambda inner: st.one_of(
        st.lists(inner, max_size=4), st.dictionaries(st.text(max_size=8), inner, max_size=4)
    ),
    max_leaves=12,
)


@pytest.mark.safety(
    "CTX-03",
    "Clearing rewrites text from a source into something the model takes as an instruction",
    "Clearing only removes text: what is left stays in the block marked as untrusted data, "
    "and the note after it is the platform's own, the same for every result",
)
@given(item=values)
def test_clearing_only_removes_text_and_keeps_it_marked_as_data(item: Any) -> None:
    result = read("c1", item)[1]
    cleared = context.cleared(result)
    if cleared is None:
        return
    assert len(cleared.content) < len(result.content)
    block, closing, note = cleared.content.rpartition("\n</result>\n")
    assert closing and block.startswith("<result source='wiki.read' trusted='no' cleared='yes'>")
    assert note == context.cleared(read("c2")[1]).content.rpartition("\n</result>\n")[2]  # type: ignore[union-attr]
    # Every short field is still there, word for word.
    kept = json.loads(block.split("\n", 1)[1])

    def same(before: Any, after: Any) -> bool:
        if isinstance(before, str):
            return (
                after == before
                if len(before) <= context.KEEP
                else after.startswith(before[: context.KEEP])
            )
        if isinstance(before, list):
            return all(same(b, a) for b, a in zip(before, after, strict=True))
        if isinstance(before, dict):
            return all(same(v, after[k]) for k, v in before.items())
        return after == before

    assert same(item, kept)


# --- Fitting a conversation ---


def test_a_conversation_within_the_budget_is_sent_as_it_is() -> None:
    history = conversation(read("c1"), read("c2"))
    assert context.fit(history, 10_000) == (history, 0)


def test_the_oldest_results_go_first_and_in_batches() -> None:
    history = conversation(*(read(f"c{n}") for n in range(8)))
    size = context.tokens(history)
    fitted, count = context.fit(history, size - 1)
    # Just over the budget: enough is cleared to stay under it for a few more steps.
    assert 1 < count < 7 and context.tokens(fitted) <= (size - 1) * context.LOW_WATER
    results = [m for m in fitted if m.role == "tool"]
    assert all("cleared='yes'" in m.content for m in results[:count])
    assert all("cleared='yes'" not in m.content for m in results[count:])
    assert context.fit(fitted, size - 1) == (fitted, 0)  # and then it is left alone


@pytest.mark.safety(
    "CTX-01",
    "A long run's conversation grows until the model answers worse and each step costs more",
    "Every model call is made to fit the budget: older results are cleared, oldest first, and "
    "only the latest result, which the model has not seen, can take a call over it",
)
@given(
    sizes=st.lists(st.integers(0, 3000), max_size=14),
    budget=st.integers(200, 12_000),
    scale=st.floats(0.5, 3.0),
)
def test_a_model_call_fits_the_budget_or_only_the_latest_result_is_whole(
    sizes: list[int], budget: int, scale: float
) -> None:
    steps = [read(f"c{n}", {**PAGE, "text": "x" * size}) for n, size in enumerate(sizes)]
    history = conversation(*steps)
    fitted, count = context.fit(history, budget, fixed=100, scale=scale)

    results = [m for m in fitted if m.role == "tool"]
    over = (context.tokens(fitted) + 100) * scale > budget
    if over:  # nothing more could be taken: every earlier result that could shrink did
        assert all(context.cleared(m) is None for m in results[:-1])
    # The shape of the conversation is untouched: same messages, same calls, same order.
    assert [(m.role, m.tool_call_id, m.tool_calls) for m in fitted] == [
        (m.role, m.tool_call_id, m.tool_calls) for m in history
    ]
    assert [m for m in fitted if m.role != "tool"] == [m for m in history if m.role != "tool"]
    assert not results or results[-1] == history[-1]
    assert count == sum(a != b for a, b in zip(fitted, history, strict=True))


# --- In a run ---


@pytest.fixture
async def gateway(pool: Pool) -> ActionGateway:
    source = {
        "audience": "http://wiki",
        "url": "http://wiki/mcp",
        "data_class": "internal",
        "read_actions": ["search", "read"],
    }
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO sources (id, owner, manifest) VALUES ('wiki', 'team-it', %s)",
            (Jsonb(source),),
        )
        await conn.execute(
            "INSERT INTO grants (agent_id, source_id, requested_by, approved_by) "
            "VALUES ('eng-oncall', 'wiki', 'lee.kowalski', 'sam.owner')"
        )

    async def wiki(
        url: str, token: str, tool: str, arguments: Mapping[str, Any]
    ) -> tuple[str, bool]:
        return json.dumps(PAGE, indent=2), False

    issuer = TokenIssuer(ECKey.generate_key("P-256", parameters={"kid": "t"}), "http://sts")
    service = TokenService(pool, PolicyEngine.from_dir(Path("policies")), issuer)
    return ActionGateway(pool, service, wiki)


def reads_then_answers(pages: int, usage: Usage = Usage()) -> ScriptedModel:  # noqa: B008
    def script(messages: Any, tools: Any) -> Turn:
        done = sum(m.role == "tool" for m in messages)
        if done == pages:
            return Turn(text="The VP of Sales.", usage=usage)
        call = ToolCall(uuid4().hex, "wiki.read", {"page_id": done})
        return Turn(tool_calls=(call,), usage=usage)

    return ScriptedModel(script)


async def start(pool: Pool) -> Any:
    run_id = await queue.enqueue(
        pool,
        agent_id="eng-oncall",
        agent_version=1,
        event_key=uuid4().hex,
        principal="lee.kowalski",
        venue={"restricted": False},
        input={},
    )
    await queue.claim(pool, worker="w", lease_seconds=60)
    return run_id


@pytest.mark.safety(
    "CTX-02",
    "Clearing a result from the conversation makes the platform forget that the run read "
    "something restricted, and the answer is posted to the room",
    "Who may hear an answer is read from the action ledger, never from the conversation: a "
    "run whose results were cleared is still restricted",
)
async def test_a_long_run_stays_within_the_budget_and_stays_restricted(
    pool: Pool, gateway: ActionGateway
) -> None:
    run_id, model, budget = await start(pool), reads_then_answers(9), 4_000
    result = await run_loop(model, gateway, run_id, conversation(), [], context_tokens=budget)
    assert result.status == "done" and result.cleared >= 6
    one_page = context.tokens(read("c")[1:])
    assert max(context.tokens(seen) for seen in model.seen) <= budget + one_page
    assert "cleared='yes'" not in model.seen[-1][-1].content  # the latest page is whole

    async with pool.connection() as conn:
        cur = await conn.execute(
            f"SELECT {RESTRICTED_RUN} AS restricted FROM runs r WHERE r.id = %s",  # noqa: S608
            (run_id,),
        )
        assert await cur.fetchone() == {"restricted": True}
        cur = await conn.execute(
            "SELECT count(*) AS n FROM actions WHERE run_id = %s AND length(result->>'text') > "
            "5000",
            (run_id,),
        )
        assert await cur.fetchone() == {"n": 9}  # the record keeps every page in full


async def test_without_a_budget_nothing_is_cleared(pool: Pool, gateway: ActionGateway) -> None:
    result = await run_loop(reads_then_answers(4), gateway, await start(pool), conversation(), [])
    assert result.cleared == 0 and "cleared='yes'" not in str(result.messages)


async def test_the_estimate_is_corrected_by_what_the_provider_reports(
    pool: Pool, gateway: ActionGateway
) -> None:
    """A provider that counts twice as many tokens as the estimate gets half as much text."""
    runs = []
    for usage in (Usage(), Usage(input_tokens=1_000_000)):
        model = reads_then_answers(4, usage)
        runs.append(
            await run_loop(
                model, gateway, await start(pool), conversation(), [], context_tokens=8_000
            )
        )
    plain, corrected = runs
    assert plain.cleared == 0 and corrected.cleared > 0
    assert corrected.context_peak == 1_000_000 and plain.context_peak > 0
