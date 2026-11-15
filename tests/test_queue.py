"""Queue guarantees: exactly-once runs, one worker per run, recovery, no held workers."""

import asyncio
from uuid import UUID

from sqlalchemy import select

from coworkers.store import queue
from coworkers.store.db import Pool, fetch_all
from coworkers.store.tables import agents, outbox


async def enqueue(pool: Pool, key: str) -> UUID | None:
    return await queue.enqueue(
        pool,
        agent_id="eng-oncall",
        agent_version=1,
        event_key=key,
        principal="lee.kowalski",
        venue={"surface": "mattermost", "channel": "eng-all"},
        input={"text": "who owns billing?"},
    )


async def test_same_event_twice_creates_one_run(pool: Pool) -> None:
    first = await enqueue(pool, "post-1")
    assert first is not None
    assert await enqueue(pool, "post-1") is None


async def test_concurrent_workers_never_share_a_run(pool: Pool) -> None:
    for i in range(20):
        await enqueue(pool, f"post-{i}")
    claims = await asyncio.gather(
        *(queue.claim(pool, worker=f"w{i}", lease_seconds=30) for i in range(40))
    )
    ids = [c["id"] for c in claims if c]
    assert len(ids) == 20
    assert len(set(ids)) == 20


async def test_expired_lease_is_picked_up_by_another_worker(pool: Pool) -> None:
    run_id = await enqueue(pool, "post-1")
    assert await queue.claim(pool, worker="w1", lease_seconds=0)
    again = await queue.claim(pool, worker="w2", lease_seconds=30)
    assert again is not None and again["id"] == run_id and again["attempts"] == 2
    assert not await queue.heartbeat(pool, again["id"], worker="w1", lease_seconds=30)
    assert await queue.heartbeat(pool, again["id"], worker="w2", lease_seconds=30)


async def test_a_worker_that_lost_its_run_cannot_answer_for_it(pool: Pool) -> None:
    """Its lease ran out and another worker took over: only one of them may reply."""
    run_id = await enqueue(pool, "post-1")
    assert run_id is not None
    await queue.claim(pool, worker="slow", lease_seconds=0)
    await queue.claim(pool, worker="next", lease_seconds=30)

    assert not await queue.finish(pool, run_id, worker="slow", usage={}, reply="late answer")
    assert await queue.finish(pool, run_id, worker="next", usage={}, reply="the answer")
    async with pool.connect() as conn:
        rows = await fetch_all(conn, select(outbox.c.payload["text"].astext.label("text")))
    assert rows == [{"text": "the answer"}]


async def test_suspended_run_holds_no_worker_and_resumes_with_its_conversation(pool: Pool) -> None:
    run_id = await enqueue(pool, "post-1")
    assert run_id is not None
    await queue.claim(pool, worker="w1", lease_seconds=30)
    await queue.save_steps(pool, run_id, [{"role": "user", "content": "open a postmortem"}])
    await queue.suspend(pool, run_id, worker="w1")

    assert await queue.claim(pool, worker="w2", lease_seconds=30) is None
    async with pool.begin() as conn:
        assert await queue.resume(conn, run_id)
        assert not await queue.resume(conn, run_id)

    resumed = await queue.claim(pool, worker="w2", lease_seconds=30)
    assert resumed is not None and resumed["id"] == run_id
    assert await queue.load_steps(pool, run_id) == [
        {"role": "user", "content": "open a postmortem"}
    ]


async def enqueue_for(pool: Pool, agent: str, key: str) -> None:
    await queue.enqueue(
        pool,
        agent_id=agent,
        agent_version=1,
        event_key=key,
        principal="lee.kowalski",
        venue={"surface": "mattermost"},
        input={"text": "x"},
    )


async def add_deal_desk(pool: Pool) -> None:
    async with pool.begin() as conn:
        await conn.execute(
            agents.insert().values(
                id="deal-desk", home_channel="team-deal-desk", sponsor="ada", status="published"
            )
        )


async def claim_capped(pool: Pool) -> str | None:
    run = await queue.claim(pool, worker="w", lease_seconds=60, per_agent=2)
    return run["agent_id"] if run else None


async def test_one_agents_backlog_does_not_take_every_worker(pool: Pool) -> None:
    """Hundreds of teams share the workers: a busy agent gets its share, not all of them."""
    await add_deal_desk(pool)
    for i in range(5):
        await enqueue_for(pool, "eng-oncall", f"busy-{i}")
    await enqueue_for(pool, "deal-desk", "quiet-1")

    claims = [await claim_capped(pool) for _ in range(3)]
    assert claims == ["eng-oncall", "eng-oncall", "deal-desk"]  # passed over at its cap


async def test_a_capped_agent_takes_idle_workers_when_nobody_else_waits(pool: Pool) -> None:
    """The cap rations workers between teams; it does not leave them idle."""
    for i in range(4):
        await enqueue_for(pool, "eng-oncall", f"busy-{i}")

    claims = [await claim_capped(pool) for _ in range(5)]
    assert claims == ["eng-oncall"] * 4 + [None]


async def test_a_capped_agent_waits_while_another_agent_has_queued_runs(pool: Pool) -> None:
    """Over its cap, a busy agent comes last: every waiting run of another team goes first,
    even ones queued after its own."""
    await add_deal_desk(pool)
    for i in range(4):
        await enqueue_for(pool, "eng-oncall", f"busy-{i}")
    assert [await claim_capped(pool) for _ in range(3)] == ["eng-oncall"] * 3  # one over

    await enqueue_for(pool, "deal-desk", "quiet-1")
    await enqueue_for(pool, "deal-desk", "quiet-2")
    claims = [await claim_capped(pool) for _ in range(4)]
    assert claims == ["deal-desk", "deal-desk", "eng-oncall", None]


async def test_saving_a_conversation_again_writes_only_what_is_new(pool: Pool) -> None:
    run_id = await enqueue(pool, "post-1")
    assert run_id is not None
    first = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "two"}]
    await queue.save_steps(pool, run_id, first)
    await queue.save_steps(pool, run_id, [*first, {"role": "user", "content": "three"}])
    assert [m["content"] for m in await queue.load_steps(pool, run_id)] == ["one", "two", "three"]


async def test_runs_of_consulted_agents_do_not_count_against_the_person(pool: Pool) -> None:
    await enqueue(pool, "post-1")
    await queue.enqueue(
        pool,
        agent_id="eng-oncall",
        agent_version=1,
        event_key="ask:1",
        principal="lee.kowalski",
        venue={"surface": "agent", "parent_run": "x"},
        input={"text": "x"},
    )
    assert await queue.started_recently(pool, "lee.kowalski") == 1
    assert await queue.started_recently(pool, "someone.else") == 0
