"""No decision, no token: the service decides from the platform's records, then issues."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from joserfc.jwk import ECKey
from records import execute, insert, query, query_one
from sqlalchemy import Executable, func, select, update

from coworkers.policy import PolicyEngine
from coworkers.store import audit, queue
from coworkers.store.db import Pool
from coworkers.store.tables import agents, approvals, audit_events, grants, sources
from coworkers.sts import Denied, Granted, NeedsApproval, TokenIssuer, TokenService, TokenVerifier

ISSUER = "http://sts.test"
AUDIENCE = "http://connectors/tickets"
ARGS = {"project": "eng", "subject": "Postmortem", "description": "what happened"}


@pytest.fixture
def issuer() -> TokenIssuer:
    return TokenIssuer(ECKey.generate_key("P-256", parameters={"kid": "t"}), ISSUER)


@pytest.fixture
async def service(pool: Pool, issuer: TokenIssuer) -> TokenService:
    manifest = {"audience": AUDIENCE, "url": AUDIENCE + "/mcp", "data_class": "internal"}
    await insert(pool, sources, {"id": "tickets", "owner": "team-it", "manifest": manifest})
    await insert(
        pool,
        grants,
        {
            "agent_id": "eng-oncall",
            "source_id": "tickets",
            "requested_by": "lee.kowalski",
            "approved_by": "sam.owner",
        },
    )
    return TokenService(pool, PolicyEngine.from_dir(Path("policies")), issuer)


async def running_run(
    pool: Pool, *, restricted: bool = False, principal: str = "lee.kowalski"
) -> UUID:
    run_id = await queue.enqueue(
        pool,
        agent_id="eng-oncall",
        agent_version=1,
        event_key=uuid4().hex,
        principal=principal,
        venue={"channel": "eng-all", "restricted": restricted},
        input={"text": "x"},
    )
    assert run_id is not None
    await queue.claim(pool, worker="w", lease_seconds=60)
    return run_id


async def test_read_is_granted_with_a_token_for_that_user_and_action(
    pool: Pool, service: TokenService, issuer: TokenIssuer
) -> None:
    run_id = await running_run(pool)
    grant = await service.request(run_id, "c1", "tickets.search", {"query": "vpn"})
    assert isinstance(grant, Granted)
    claims = TokenVerifier(issuer.jwks(), issuer=ISSUER, audience=AUDIENCE).authorize(
        grant.token, action="tickets.search", arguments={"query": "vpn"}
    )
    assert (claims.subject, claims.agent, claims.run_id) == (
        "lee.kowalski",
        "agent:eng-oncall",
        str(run_id),
    )


@pytest.mark.safety(
    "STS-01",
    "An agent changes something without anyone agreeing",
    "Writes are `ask` by default: no token until the named approver decides",
)
async def test_write_needs_a_human_and_issues_nothing(pool: Pool, service: TokenService) -> None:
    run_id = await running_run(pool)
    grant = await service.request(run_id, "c1", "tickets.create", ARGS)
    assert isinstance(grant, NeedsApproval)
    assert grant.approver == "lee.kowalski"


async def test_approval_covers_only_the_exact_arguments(pool: Pool, service: TokenService) -> None:
    run_id = await running_run(pool)
    pending = await service.request(run_id, "c1", "tickets.create", ARGS)
    assert isinstance(pending, NeedsApproval)
    await execute(
        pool,
        update(approvals)
        .where(approvals.c.id == UUID(pending.approval_id))
        .values(decision="approved", decided_by="lee.kowalski"),
    )
    assert isinstance(await service.request(run_id, "c1", "tickets.create", ARGS), Granted)
    swapped = await service.request(run_id, "c1", "tickets.create", {**ARGS, "project": "security"})
    assert isinstance(swapped, NeedsApproval)
    # The earlier yes is void: the person is shown the new payload and decides again.
    asked_again = await query_one(
        pool,
        select(
            approvals.c.decision,
            approvals.c.posted_at,
            approvals.c.arguments["project"].astext.label("project"),
        ).where(approvals.c.id == UUID(swapped.approval_id)),
    )
    assert asked_again == {"decision": None, "posted_at": None, "project": "security"}
    assert isinstance(await service.request(run_id, "c1", "tickets.create", ARGS), NeedsApproval)


@pytest.mark.safety(
    "STS-02",
    "A forbidden action is approved by a well-meaning human",
    "Deny is final; approval does not apply",
)
async def test_forbidden_action_is_denied_even_if_approved(
    pool: Pool, service: TokenService
) -> None:
    run_id = await running_run(pool)
    grant = await service.request(run_id, "c1", "tickets.delete", {"issue_id": 1})
    assert isinstance(grant, Denied)
    assert "platform.ceiling.no-delete" in grant.reason


@pytest.mark.safety(
    "STS-03",
    "A run from a restricted venue reaches a source",
    "The venue floor denies every action; the venue is read from the platform's records, not "
    "from the worker",
)
async def test_restricted_venue_gets_no_token(pool: Pool, service: TokenService) -> None:
    run_id = await running_run(pool, restricted=True)
    grant = await service.request(run_id, "c1", "tickets.search", {"query": "vpn"})
    assert isinstance(grant, Denied)
    assert "platform.floor.restricted-venue" in grant.reason


@pytest.mark.safety(
    "STS-04",
    "A misbehaving agent keeps working after it is suspended or its access is revoked",
    "Every action is decided afresh from current records, so suspension and revocation apply "
    "to the next action",
)
@pytest.mark.parametrize(
    "change",
    [
        update(agents).values(status="suspended"),
        update(grants).values(revoked_at=func.now()),
        update(grants).values(expires_at=func.now() - timedelta(minutes=1)),
    ],
    ids=["suspended", "revoked", "expired"],
)
async def test_suspension_and_revocation_stop_issuance_at_once(
    pool: Pool, service: TokenService, change: Executable
) -> None:
    run_id = await running_run(pool)
    assert isinstance(
        await service.request(run_id, "c1", "tickets.search", {"query": "a"}), Granted
    )
    await execute(pool, change)
    assert isinstance(await service.request(run_id, "c2", "tickets.search", {"query": "a"}), Denied)


@pytest.mark.safety(
    "STS-05",
    "An agent uses a source its team was never granted",
    "No live grant, no token",
)
async def test_source_without_a_grant_is_denied(pool: Pool, service: TokenService) -> None:
    run_id = await running_run(pool)
    assert isinstance(await service.request(run_id, "c1", "code.owners", {"service": "x"}), Denied)


@pytest.mark.safety(
    "STS-06",
    "A worker asks for tokens for a run that is over or not its own",
    "Tokens are issued only for a run that is currently running",
)
async def test_a_finished_run_cannot_obtain_tokens(pool: Pool, service: TokenService) -> None:
    run_id = await running_run(pool)
    await queue.finish(pool, run_id, worker="w", usage={})
    assert isinstance(await service.request(run_id, "c1", "tickets.search", {"query": "a"}), Denied)


@pytest.mark.safety(
    "APP-05",
    "One person's 'allow for 30 days' lets the agent change things in someone else's name "
    "without asking them",
    "A standing approval covers only runs in the name of the person who gave it",
)
async def test_a_standing_approval_covers_only_the_person_who_gave_it(
    pool: Pool, service: TokenService
) -> None:
    await insert(
        pool,
        grants,
        {
            "agent_id": "eng-oncall",
            "source_id": "tickets",
            "action": "tickets.create",
            "requested_by": "agent:eng-oncall",
            "approved_by": "lee.kowalski",
            "expires_at": datetime.now(UTC) + timedelta(days=30),
        },
    )
    mine = await running_run(pool)
    assert isinstance(await service.request(mine, "c1", "tickets.create", ARGS), Granted)

    theirs = await running_run(pool, principal="ada.lopez")
    asked = await service.request(theirs, "c1", "tickets.create", ARGS)
    assert isinstance(asked, NeedsApproval) and asked.approver == "ada.lopez"


@pytest.mark.safety(
    "AUD-01",
    "Someone edits or removes audit events",
    "Each event commits to the one before it; verification finds the first altered row",
)
async def test_every_decision_is_audited_and_the_chain_detects_tampering(
    pool: Pool, service: TokenService
) -> None:
    run_id = await running_run(pool)
    await service.request(run_id, "c1", "tickets.search", {"query": "a"})
    await service.request(run_id, "c2", "tickets.delete", {"issue_id": 1})
    kinds = [
        r["kind"]
        for r in await query(pool, select(audit_events.c.kind).order_by(audit_events.c.seq))
    ]
    assert kinds == ["decision", "token.issued", "decision"]
    assert await audit.verify(pool) is None
    await execute(
        pool,
        update(audit_events).where(audit_events.c.seq == 3).values(detail={"effect": "allow"}),
    )
    assert await audit.verify(pool) == 3
