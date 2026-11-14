"""The worker around the loop: what a person gets when a run ends well, or cannot be run."""

from typing import Any, cast
from uuid import UUID

from psycopg.types.json import Jsonb

from coworkers import worker
from coworkers.agent.gateway import ActionGateway
from coworkers.config import get_settings
from coworkers.model import ScriptedModel, Turn
from coworkers.store import queue
from coworkers.store.db import Pool

MANIFEST = {"id": "eng-oncall", "home_channel": "team-eng-sre-core", "instructions": "Help."}
NO_GATEWAY = cast(ActionGateway, None)  # these runs take no action


async def queued(pool: Pool) -> UUID:
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent_versions (agent_id, version, manifest, created_by) "
            "VALUES ('eng-oncall', 1, %s, 'ada') ON CONFLICT DO NOTHING",
            (Jsonb(MANIFEST),),
        )
    run_id = await queue.enqueue(
        pool,
        agent_id="eng-oncall",
        agent_version=1,
        event_key="post-1",
        principal="lee.kowalski",
        venue={"surface": "mattermost", "channel_name": "eng-all", "restricted": False},
        input={"text": "hello"},
    )
    assert run_id is not None
    return run_id


async def state(pool: Pool) -> dict[str, Any]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT r.state, r.error, (SELECT count(*) FROM run_steps s WHERE s.run_id = r.id) "
            "AS steps, ARRAY(SELECT o.payload->>'text' FROM outbox o WHERE o.run_id = r.id "
            "ORDER BY o.id) AS replies FROM runs r"
        )
        row = await cur.fetchone()
    assert row is not None
    return row


async def test_a_finished_run_leaves_one_reply_and_its_conversation(pool: Pool) -> None:
    await queued(pool)
    run = await queue.claim(pool, worker=worker.WORKER, lease_seconds=60)
    assert run is not None
    model = ScriptedModel([Turn(text="Hello Lee.")])
    await worker._traced(pool, get_settings(), model, NO_GATEWAY, run)
    assert await state(pool) == {
        "state": "done",
        "error": None,
        "steps": 3,  # system, user, assistant
        "replies": ["Hello Lee."],
    }


async def test_a_failing_model_ends_the_run_with_an_apology_not_silence(pool: Pool) -> None:
    await queued(pool)
    run = await queue.claim(pool, worker=worker.WORKER, lease_seconds=60)
    assert run is not None

    def broken(messages: Any, tools: Any) -> Turn:
        raise RuntimeError("provider said no: sk-secret prompt text")

    await worker._traced(pool, get_settings(), ScriptedModel(broken), NO_GATEWAY, run)
    after = await state(pool)
    assert (after["state"], after["replies"]) == ("failed", [worker.FAILED])
    assert "sk-secret" not in worker.FAILED


async def test_a_run_that_keeps_killing_its_worker_is_ended_with_an_apology(pool: Pool) -> None:
    await queued(pool)
    run = None
    for _ in range(queue.MAX_ATTEMPTS + 1):  # each claim finds the lease of the last one expired
        run = await queue.claim(pool, worker=worker.WORKER, lease_seconds=0)
    assert run is not None and run["attempts"] > queue.MAX_ATTEMPTS

    never_asked = ScriptedModel([])
    await worker._traced(pool, get_settings(), never_asked, NO_GATEWAY, run)
    after = await state(pool)
    assert (after["state"], after["replies"]) == ("failed", [worker.FAILED])
    assert "too many attempts" in after["error"]
    assert await queue.claim(pool, worker="other", lease_seconds=60) is None
