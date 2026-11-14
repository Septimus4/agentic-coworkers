"""Queue guarantees: exactly-once runs, one worker per run, recovery, no held workers."""

import asyncio
from uuid import UUID

from coworkers.store import queue
from coworkers.store.db import Pool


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


async def test_run_that_keeps_crashing_is_failed_not_retried_forever(pool: Pool) -> None:
    await enqueue(pool, "post-1")
    for _ in range(queue.MAX_ATTEMPTS):
        assert await queue.claim(pool, worker="w", lease_seconds=0)
    assert await queue.claim(pool, worker="w", lease_seconds=0) is None
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT state, error FROM runs")).fetchone()
    assert row is not None and (row["state"], row["error"]) == ("failed", "too many attempts")


async def test_suspended_run_holds_no_worker_and_resumes_with_its_conversation(pool: Pool) -> None:
    run_id = await enqueue(pool, "post-1")
    assert run_id is not None
    await queue.claim(pool, worker="w1", lease_seconds=30)
    await queue.save_steps(pool, run_id, [{"role": "user", "content": "open a postmortem"}])
    await queue.suspend(pool, run_id, worker="w1")

    assert await queue.claim(pool, worker="w2", lease_seconds=30) is None
    assert await queue.resume(pool, run_id)
    assert not await queue.resume(pool, run_id)

    resumed = await queue.claim(pool, worker="w2", lease_seconds=30)
    assert resumed is not None and resumed["id"] == run_id
    assert await queue.load_steps(pool, run_id) == [
        {"role": "user", "content": "open a postmortem"}
    ]
