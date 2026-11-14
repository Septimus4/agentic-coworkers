"""No decision, no token: the service decides from the platform's records, then issues."""

from pathlib import Path
from uuid import UUID, uuid4

import pytest
from joserfc.jwk import ECKey
from psycopg.types.json import Jsonb

from coworkers.policy import PolicyEngine
from coworkers.store import audit, queue
from coworkers.store.db import Pool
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
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO sources (id, owner, manifest) VALUES ('tickets', 'team-it', %s)",
            (Jsonb(manifest),),
        )
        await conn.execute(
            "INSERT INTO grants (agent_id, source_id, requested_by, approved_by) "
            "VALUES ('eng-oncall', 'tickets', 'lee.kowalski', 'sam.owner')"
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
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE approvals SET decision = 'approved', decided_by = 'lee.kowalski' WHERE id = %s",
            (pending.approval_id,),
        )
    assert isinstance(await service.request(run_id, "c1", "tickets.create", ARGS), Granted)
    swapped = await service.request(run_id, "c1", "tickets.create", {**ARGS, "project": "security"})
    assert isinstance(swapped, NeedsApproval)
    # The earlier yes is void: the person is shown the new payload and decides again.
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT decision, posted_at, arguments->>'project' AS project FROM approvals "
            "WHERE id = %s",
            (swapped.approval_id,),
        )
        assert await cur.fetchone() == {"decision": None, "posted_at": None, "project": "security"}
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
    "sql",
    [
        "UPDATE agents SET status = 'suspended'",
        "UPDATE grants SET revoked_at = now()",
        "UPDATE grants SET expires_at = now() - interval '1 minute'",
    ],
)
async def test_suspension_and_revocation_stop_issuance_at_once(
    pool: Pool, service: TokenService, sql: str
) -> None:
    run_id = await running_run(pool)
    assert isinstance(
        await service.request(run_id, "c1", "tickets.search", {"query": "a"}), Granted
    )
    async with pool.connection() as conn:
        await conn.execute(sql)  # type: ignore[arg-type]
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
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO grants (agent_id, source_id, action, requested_by, approved_by, "
            "expires_at) VALUES ('eng-oncall', 'tickets', 'tickets.create', 'agent:eng-oncall', "
            "'lee.kowalski', now() + interval '30 days')"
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
    async with pool.connection() as conn:
        kinds = [
            r["kind"]
            for r in await (
                await conn.execute("SELECT kind FROM audit_events ORDER BY seq")
            ).fetchall()
        ]
    assert kinds == ["decision", "token.issued", "decision"]
    assert await audit.verify(pool) is None
    async with pool.connection() as conn:
        await conn.execute('UPDATE audit_events SET detail = \'{"effect": "allow"}\' WHERE seq = 3')
    assert await audit.verify(pool) == 3
