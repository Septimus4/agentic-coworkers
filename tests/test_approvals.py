"""Only the named approver can decide, once, and only a surface-signed button counts."""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from records import add_source, query_one, scalar
from sqlalchemy import func, select

from coworkers import approvals
from coworkers.store import audit, queue
from coworkers.store.db import Pool
from coworkers.store.tables import approvals as approvals_table
from coworkers.store.tables import grants, runs

ARGS = {"project": "eng", "subject": "Postmortem"}


@pytest.fixture
async def approval(pool: Pool) -> UUID:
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
    await add_source(pool, "tickets", {}, owner="t")
    approval_id = await scalar(
        pool,
        approvals_table.insert()
        .values(
            run_id=run_id,
            call_id="c1",
            action="tickets.create",
            arguments=ARGS,
            args_sha256="abc",
            approver="lee.kowalski",
        )
        .returning(approvals_table.c.id),
    )
    assert approval_id is not None
    await queue.suspend(pool, run_id, worker="w")
    return approval_id


async def state(pool: Pool) -> tuple[str, str | None]:
    run = await query_one(pool, select(runs.c.state))
    appr = await query_one(pool, select(approvals_table.c.decision))
    assert run and appr
    return run["state"], appr["decision"]


async def test_approver_approves_and_the_run_is_requeued(pool: Pool, approval: UUID) -> None:
    outcome = await approvals.decide(pool, approval, "approve", "lee.kowalski")
    assert outcome.accepted
    assert await state(pool) == ("queued", "approved")
    assert await audit.verify(pool) is None


@pytest.mark.safety(
    "APP-01",
    "Someone other than the named approver clicks Approve",
    "Only the named approver's decision is accepted",
)
async def test_someone_else_cannot_decide(pool: Pool, approval: UUID) -> None:
    outcome = await approvals.decide(pool, approval, "approve", "mallory")
    assert not outcome.accepted
    assert "Only @lee.kowalski" in outcome.message
    assert await state(pool) == ("waiting_approval", None)


@pytest.mark.safety(
    "APP-02",
    "A declined request is approved afterwards, or the reverse",
    "The first decision stands",
)
async def test_a_decision_is_final(pool: Pool, approval: UUID) -> None:
    await approvals.decide(pool, approval, "decline", "lee.kowalski")
    again = await approvals.decide(pool, approval, "approve", "lee.kowalski")
    assert not again.accepted
    assert await state(pool) == ("queued", "denied")


async def test_approve_for_30_days_creates_an_expiring_scoped_grant(
    pool: Pool, approval: UUID
) -> None:
    await approvals.decide(pool, approval, "approve_30d", "lee.kowalski")
    grant = await query_one(
        pool,
        select(
            grants.c.agent_id,
            grants.c.action,
            grants.c.approved_by,
            (grants.c.expires_at > func.now() + timedelta(days=29)).label("live"),
        ),
    )
    assert grant == {
        "agent_id": "eng-oncall",
        "action": "tickets.create",
        "approved_by": "lee.kowalski",
        "live": True,
    }


@pytest.mark.safety(
    "APP-03",
    "A button click is forged, or a signature is reused for another approval, choice or kind "
    "of button",
    "Buttons are signed over exactly what they stand for, with a key the worker does not hold",
)
def test_button_signature_binds_approval_and_choice() -> None:
    sig = approvals.sign("k", "id-1", "approve")
    assert approvals.verify("k", sig, "id-1", "approve")
    assert not approvals.verify("k", sig, "id-1", "approve_30d")
    assert not approvals.verify("k", sig, "id-2", "approve")
    assert not approvals.verify("other", sig, "id-1", "approve")
    assert not approvals.verify("", approvals.sign("", "id-1", "approve"), "id-1", "approve")
    # A signature for one kind of button is useless for another.
    assert not approvals.verify("k", approvals.sign("k", "share", "run-1"), "skill", "run-1")
