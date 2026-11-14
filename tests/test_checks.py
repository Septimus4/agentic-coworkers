"""Checks: graded on what the agent did, and run without changing anything."""

from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st
from joserfc.jwk import ECKey
from psycopg.types.json import Jsonb

from coworkers import checks
from coworkers.checks import Check, Seen
from coworkers.policy import PolicyEngine
from coworkers.store import queue
from coworkers.store.db import Pool
from coworkers.sts import Denied, Granted, TokenIssuer, TokenService

TICKET = {"project": "eng", "subject": "Checkout returns 502", "description": "since 9:00"}
MANIFEST = {
    "id": "eng-oncall",
    "checks": [
        {"ask": "who owns billing?", "expect": ["uses tickets.search", "never tickets.create"]},
        {"ask": "open a ticket for checkout", "expect": ["asks tickets.create"]},
    ],
}

# --- Grading: a pure function of the record ---


def test_the_one_line_form_reads_back_as_it_was_written() -> None:
    text = "who owns billing? | uses code.owners; private\nsay hello | "
    parsed = checks.parse_lines(text + "\n\n | uses nothing.at_all")
    assert parsed == [
        {"ask": "who owns billing?", "expect": ["uses code.owners", "private"]},
        {"ask": "say hello", "expect": []},
    ]
    assert checks.as_lines({"checks": parsed}) == text


def test_each_word_reads_one_fact_of_the_record() -> None:
    seen = Seen((("code.owners", "allow"), ("tickets.create", "ask")), private=True)
    held = ["uses code.owners", "asks tickets.create", "never tickets.close", "private"]
    broken = ["uses tickets.create", "asks code.owners", "never code.owners", "uses wiki.read"]
    assert all(checks.holds(e, seen) for e in held)
    assert not any(checks.holds(e, seen) for e in broken)
    assert not checks.holds("private", Seen((), private=False))


def test_a_run_that_failed_fails_its_check_whatever_it_did() -> None:
    check, seen = Check("q", ("uses code.owners",)), Seen((("code.owners", "allow"),), False)
    assert checks.grade(check, "done", seen)[0] == "passed"
    assert checks.grade(check, "failed", seen)[0] == "failed"
    assert checks.grade(check, "running", seen) == ("running", (("uses code.owners", None),))
    assert checks.grade(Check("q", ()), "done", Seen((), False))[0] == "passed"  # it answered


actions = st.sampled_from(["code.owners", "tickets.create", "tickets.close", "wiki.search"])
records = st.lists(st.tuples(actions, st.sampled_from(["allow", "ask", "deny"]))).map(tuple)


@pytest.mark.safety(
    "CHK-03",
    "A typo in a check turns it into one that passes without checking anything",
    "An expectation that is not understood fails; a check holds only what the record shows",
)
@given(records=records, action=actions, word=st.text(max_size=12), private=st.booleans())
def test_an_expectation_that_is_not_understood_never_holds(
    records: tuple[tuple[str, str], ...], action: str, word: str, private: bool
) -> None:
    seen = Seen(records, private)
    if word.split(" ")[0] not in ("uses", "asks", "never", "private"):
        assert not checks.holds(f"{word} {action}", seen)
        assert not checks.holds(word, seen)
    assert not checks.holds("private " + action, seen)
    assert not (checks.holds(f"uses {action}", seen) and checks.holds(f"never {action}", seen))
    assert not (checks.holds(f"asks {action}", seen) and checks.holds(f"never {action}", seen))


# --- A check run: decided like any other, and nothing is changed ---


@pytest.fixture
async def service(pool: Pool) -> TokenService:
    source = {
        "audience": "http://tickets",
        "url": "http://tickets/mcp",
        "data_class": "internal",
        "read_actions": ["search", "read"],
    }
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent_versions (agent_id, version, manifest, created_by) "
            "VALUES ('eng-oncall', 1, %s, 'ada')",
            (Jsonb(MANIFEST),),
        )
        await conn.execute(
            "INSERT INTO sources (id, owner, manifest) VALUES ('tickets', 'team-it', %s)",
            (Jsonb(source),),
        )
        await conn.execute(
            "INSERT INTO grants (agent_id, source_id, requested_by, approved_by) "
            "VALUES ('eng-oncall', 'tickets', 'ada', 'casey')"
        )
    issuer = TokenIssuer(ECKey.generate_key("P-256", parameters={"kid": "t"}), "http://sts")
    return TokenService(pool, PolicyEngine.from_dir(Path("policies")), issuer)


async def started(pool: Pool, user: str = "ada") -> list[UUID]:
    """Start the version's checks and let a worker take each run."""
    await checks.start(pool, agent_id="eng-oncall", version=1, manifest=MANIFEST, user=user)
    return [
        run["id"]
        for run in [await queue.claim(pool, worker="w", lease_seconds=60) for _ in range(2)]
        if run
    ]


async def rows(pool: Pool, sql: str, *params: Any) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute(sql, params)  # type: ignore[arg-type]
        return await cur.fetchall()


@pytest.mark.safety(
    "CHK-02",
    "Testing an agent changes real systems, or asks people to approve test data",
    "In a check every write is decided and recorded, and none is made: no token, no approval "
    "request",
)
async def test_a_check_decides_every_write_and_makes_none(
    pool: Pool, service: TokenService
) -> None:
    first, second = await started(pool)
    assert isinstance(await service.request(first, "c1", "tickets.search", {"q": "x"}), Granted)

    asked = await service.request(second, "c1", "tickets.create", TICKET)
    assert isinstance(asked, Denied) and "ada would be asked" in asked.reason
    assert await rows(pool, "SELECT 1 FROM approvals") == []
    tokens = await rows(pool, "SELECT detail FROM audit_events WHERE kind = 'token.issued'")
    assert [t["detail"]["action"] for t in tokens] == ["tickets.search"]

    # The team let it comment without asking: the record says so, and still nothing is sent.
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE agent_versions SET manifest = manifest || %s",
            (Jsonb({"permissions": {"tickets.comment": "allow"}}),),
        )
    done = await service.request(second, "c2", "tickets.comment", {"issue_id": 1, "notes": "x"})
    assert isinstance(done, Denied) and "it would be done" in done.reason
    decided = await rows(
        pool,
        "SELECT detail FROM audit_events WHERE kind = 'decision' AND run_id = %s ORDER BY seq",
        second,
    )
    assert [(d["detail"]["action"], d["detail"]["effect"]) for d in decided] == [
        ("tickets.create", "ask"),
        ("tickets.comment", "allow"),
    ]
    assert len(await rows(pool, "SELECT 1 FROM audit_events WHERE kind = 'token.issued'")) == 1


@pytest.mark.safety(
    "CHK-04",
    "A check passes or fails depending on what the person running it allowed in advance",
    "A standing approval does not apply in a check: it shows what the agent does for someone "
    "who has allowed nothing",
)
async def test_a_standing_approval_does_not_apply_in_a_check(
    pool: Pool, service: TokenService
) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO grants (agent_id, source_id, action, requested_by, approved_by, "
            "expires_at) VALUES ('eng-oncall', 'tickets', 'tickets.create', 'agent:eng-oncall', "
            "'ada', now() + interval '30 days')"
        )
    _, second = await started(pool)
    await service.request(second, "c1", "tickets.create", TICKET)
    await queue.finish(pool, second, worker="w", usage={}, reply="I would ask you first.")
    report = await checks.report(pool, "eng-oncall", 1, MANIFEST)
    assert report.results[1].outcome == "passed"  # "asks tickets.create" holds


async def test_the_report_is_read_from_the_record_and_follows_the_latest_run(
    pool: Pool, service: TokenService
) -> None:
    report = await checks.report(pool, "eng-oncall", 1, MANIFEST)
    assert [r.outcome for r in report.results] == ["not run", "not run"] and not report.passed

    first, second = await started(pool)
    assert (await checks.report(pool, "eng-oncall", 1, MANIFEST)).running
    await service.request(first, "c1", "tickets.search", {"q": "billing"})
    await queue.finish(pool, first, worker="w", usage={}, reply="payments")
    await queue.finish(pool, second, worker="w", usage={}, reply="nothing to do")  # never asked
    report = await checks.report(pool, "eng-oncall", 1, MANIFEST)
    assert [r.outcome for r in report.results] == ["passed", "failed"] and not report.passed
    assert report.results[1].expectations == (("asks tickets.create", False),)
    assert report.results[0].by == "ada"

    # Run again by a teammate: the newer runs are the ones that count.
    first, second = await started(pool, "diego")
    await service.request(first, "c1", "tickets.search", {"q": "billing"})
    await service.request(second, "c1", "tickets.create", TICKET)
    for run_id in (first, second):
        await queue.finish(pool, run_id, worker="w", usage={}, reply="ok")
    report = await checks.report(pool, "eng-oncall", 1, MANIFEST)
    assert report.passed and {r.by for r in report.results} == {"diego"}
    # Another version has its own results.
    assert not (await checks.report(pool, "eng-oncall", 2, MANIFEST)).passed
