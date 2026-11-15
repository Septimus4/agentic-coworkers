"""The console enforces who may do what: teams, separation of duties, and who sees content."""

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from joserfc.jwk import ECKey
from records import add_grant, add_source, add_version, execute, insert, query_one, scalar
from sqlalchemy import func, select, update

from coworkers.api.app import app
from coworkers.console import auth
from coworkers.console.access import User
from coworkers.policy import PolicyEngine
from coworkers.store import queue
from coworkers.store import tables as t
from coworkers.store.db import Pool
from coworkers.sts import Denied, Granted, TokenIssuer, TokenService

SRE, IT = "team-eng-sre-core", "team-it"


def person(name: str, *teams: str, **flags: bool) -> User:
    return User(name, name.title(), frozenset(teams), csrf=f"csrf-{name}", **flags)


ADA, DIEGO = person("ada", SRE), person("diego", SRE)  # the agent's team
CASEY = person("casey", IT)  # owns the wiki source
LEE = person("lee.kowalski", "team-eng-checkout")  # uses the agent, owns nothing
BOTH = person("robin", SRE, IT)  # on the agent's team and the source's team
AUDITOR = person("vera", "team-legal", is_auditor=True)
ADMIN = person("root", is_admin=True)

Call = Callable[..., Awaitable[httpx.Response]]


@pytest.fixture
async def call(pool: Pool) -> AsyncIterator[Call]:
    """``await call(user, "POST", path, data={...})`` as that signed-in person."""
    engine = PolicyEngine.from_dir(Path("policies"))
    app.state.pool, app.state.engine = pool, engine
    manifest = {"id": "eng-oncall", "home_channel": SRE, "instructions": "Help on-call."}
    wiki = {
        "identity": "service-account",
        "data_class": "internal",
        "audience": "http://wiki",
        "url": "http://wiki/mcp",
        "read_actions": ["search"],
        "tools": [{"name": "search", "description": "Search the wiki", "parameters": {}}],
    }
    await add_version(pool, manifest, created_by="ada", approved_by="platform-bootstrap")
    await add_source(pool, "wiki", wiki, owner=IT)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://console"
    ) as client:

        async def as_user(user: User | None, method: str, path: str, **kw: Any) -> httpx.Response:
            app.dependency_overrides.clear()
            client.cookies.clear()  # each person has their own browser
            headers = {"accept": "text/html", **kw.pop("headers", {})}
            if user is not None:
                app.dependency_overrides[auth.current_user] = lambda: user
                headers.setdefault("x-csrf-token", user.csrf)
            return await client.request(method, path, headers=headers, **kw)

        yield as_user
    app.dependency_overrides.clear()


def status_of(agent_id: str) -> Any:
    return select(t.agents.c.status).where(t.agents.c.id == agent_id)


def grant_column(name: str, grant_id: Any) -> Any:
    return select(t.grants.c[name]).where(t.grants.c.id == grant_id)


def decision_of(approval_id: Any) -> Any:
    return select(t.approvals.c.decision).where(t.approvals.c.id == approval_id)


def version_manifest(version: int) -> Any:
    v = t.agent_versions
    return select(v.c.manifest).where(v.c.agent_id == "eng-oncall", v.c.version == version)


LIVE_VERSION = select(t.agents.c.published_version).where(t.agents.c.id == "eng-oncall")
LAST_PUBLISHED = (
    select(t.audit_events.c.detail)
    .where(t.audit_events.c.kind == "agent.published")
    .order_by(t.audit_events.c.seq.desc())
    .limit(1)
)
NEW_VERSION = {
    "display_name": "Eng On-call",
    "description": "Finds owners.",
    "instructions": "Always answer in haiku.",
    "channels": "eng-all, #incidents",
}


# --- Sign-in and request forgery ---


async def test_a_browser_without_a_session_is_sent_to_the_idp(call: Call) -> None:
    response = await call(None, "GET", "/agents")
    assert response.status_code == 303
    assert response.headers["location"] == "/auth/login?next=/agents"


@pytest.mark.safety(
    "CON-01",
    "A page on another site makes a signed-in person's browser change something",
    "Every change needs the session's CSRF token; the session cookie is SameSite",
)
async def test_a_change_without_the_sessions_csrf_token_is_refused(call: Call, pool: Pool) -> None:
    response = await call(
        ADA,
        "POST",
        "/agents/eng-oncall/status",
        data={"to": "suspended"},
        headers={"x-csrf-token": "x"},
    )
    assert response.status_code == 403
    assert await scalar(pool, status_of("eng-oncall")) == "published"


# --- Rule 3: an agent is an owned, versioned artifact ---


async def test_only_the_agents_team_can_change_it(call: Call, pool: Pool) -> None:
    assert (await call(LEE, "GET", "/agents/eng-oncall/edit")).status_code == 403
    assert (
        await call(LEE, "POST", "/agents/eng-oncall/versions", data=NEW_VERSION)
    ).status_code == 403
    assert (
        await call(ADA, "POST", "/agents/eng-oncall/versions", data=NEW_VERSION)
    ).status_code == 303
    manifest = await scalar(pool, version_manifest(2))
    assert manifest["instructions"] == "Always answer in haiku."
    assert manifest["channels"] == ["eng-all", "incidents"]
    # Saved, not live: version 1 keeps running until someone else approves.
    assert await scalar(pool, LIVE_VERSION) == 1


async def test_a_teams_settings_are_saved_within_what_the_platform_offers(
    call: Call, pool: Pool
) -> None:
    settings = {
        **NEW_VERSION,
        "model": "a-model-the-platform-does-not-offer",
        "max_steps": "500",
        "permission:wiki.search": "off",
        "permission:tickets.comment": "allow",
        "permission:tickets.close": "",  # as the platform decides
        "permission:not-an-action": "allow",
        "permission:tickets.delete": "whatever",
    }
    await call(ADA, "POST", "/agents/eng-oncall/versions", data=settings)
    manifest = await scalar(pool, version_manifest(2))
    assert manifest["model"] == "default"
    assert manifest["limits"] == {"max_steps": 12}
    assert manifest["permissions"] == {"tickets.comment": "allow", "wiki.search": "off"}
    # Like any change, it applies only once someone else has approved it.
    assert await scalar(pool, LIVE_VERSION) == 1
    # The form offers a choice for each action of a source the agent has, or has asked for.
    await call(ADA, "POST", "/agents/eng-oncall/grants", data={"source_id": "wiki"})
    form = (await call(ADA, "GET", "/agents/eng-oncall/edit")).text
    assert 'name="permission:wiki.search"' in form


@pytest.mark.safety(
    "CON-02",
    "One person changes what an agent does and puts it live alone",
    "A version is published only by a second member of the team, never its author, never a "
    "platform admin",
)
async def test_a_version_goes_live_only_when_a_second_team_member_approves(
    call: Call, pool: Pool
) -> None:
    await call(ADA, "POST", "/agents/eng-oncall/versions", data=NEW_VERSION)
    approve = "/agents/eng-oncall/versions/2/approve"
    for not_allowed in (ADA, LEE, ADMIN):  # the author, an outsider, even a platform admin
        assert (await call(not_allowed, "POST", approve)).status_code == 403
        assert await scalar(pool, LIVE_VERSION) == 1
    assert (await call(DIEGO, "POST", approve)).status_code == 303
    assert await scalar(pool, LIVE_VERSION) == 2
    event = await scalar(pool, LAST_PUBLISHED)
    assert event == {"version": 2, "author": "ada", "checks_passed": 0}


async def test_a_new_agent_is_a_draft_of_ones_own_team_invisible_to_others(
    call: Call, pool: Pool
) -> None:
    form = {"agent_id": "sre-helper", "team": IT, "template": "knowledge", "sources": ["wiki"]}
    assert (await call(ADA, "POST", "/agents", data=form)).status_code == 403  # not her team
    assert (await call(ADA, "POST", "/agents", data={**form, "team": SRE})).status_code == 303
    assert await scalar(pool, status_of("sre-helper")) == "draft"
    # The chosen source became a request to its owners, not access.
    assert (
        await scalar(
            pool, select(t.grants.c.approved_by).where(t.grants.c.agent_id == "sre-helper")
        )
        is None
    )
    assert (await call(LEE, "GET", "/agents/sre-helper")).status_code == 404
    assert "sre-helper" not in (await call(LEE, "GET", "/agents")).text
    assert "sre-helper" in (await call(DIEGO, "GET", "/agents")).text


@pytest.mark.safety(
    "CON-05",
    "Nobody can stop an agent quickly",
    "The owning team or a platform admin suspends it; every further action is refused",
)
async def test_suspending_is_open_to_the_team_and_admins_and_stops_every_action(
    call: Call, pool: Pool
) -> None:
    suspend = {"to": "suspended"}
    assert (await call(LEE, "POST", "/agents/eng-oncall/status", data=suspend)).status_code == 403
    assert (await call(ADMIN, "POST", "/agents/eng-oncall/status", data=suspend)).status_code == 303
    assert await scalar(pool, status_of("eng-oncall")) == "suspended"

    await add_grant(pool, "wiki", requested_by="ada", approved_by="casey")
    run_id = await start_run(pool, {"surface": "mattermost", "restricted": False})
    denied = await token_service(pool).request(run_id, "c1", "wiki.search", {"query": "vpn"})
    assert isinstance(denied, Denied) and "platform.floor.agent-not-active" in denied.reason


# --- Sources: the owner decides, and never the person who asked ---


@pytest.mark.safety(
    "CON-03",
    "A team gives its own agent access to another team's system",
    "Access is decided by the source's owners and never by the requester, even one who is "
    "also an owner",
)
async def test_access_is_granted_by_the_sources_team_not_by_the_requester(
    call: Call, pool: Pool
) -> None:
    ask = {"source_id": "wiki", "note": "runbooks live there"}
    assert (await call(LEE, "POST", "/agents/eng-oncall/grants", data=ask)).status_code == 403
    assert (await call(BOTH, "POST", "/agents/eng-oncall/grants", data=ask)).status_code == 303
    grant_id = await scalar(pool, select(t.grants.c.id).where(t.grants.c.agent_id == "eng-oncall"))
    decide = f"/grants/{grant_id}/decide"
    approve = {"choice": "approve", "days": "30"}

    # Not the agent's team, and not the requester even though they are on the owning team.
    for not_allowed in (ADA, BOTH, ADMIN):
        assert (await call(not_allowed, "POST", decide, data=approve)).status_code == 403
    assert (await call(CASEY, "POST", decide, data={**approve, "days": "9999"})).status_code == 400
    assert await scalar(pool, grant_column("approved_by", grant_id)) is None

    assert (await call(CASEY, "POST", decide, data=approve)).status_code == 303
    expires_at = await scalar(pool, grant_column("expires_at", grant_id))
    days = round((expires_at - datetime.now(UTC)).total_seconds() / 86400)
    assert (await scalar(pool, grant_column("approved_by", grant_id)), days) == (
        "casey",
        30,
    )
    assert "wiki.search" in (await call(LEE, "GET", "/agents/eng-oncall")).text  # now in its table

    # Either side can end it; someone unrelated cannot.
    assert (await call(LEE, "POST", f"/grants/{grant_id}/revoke")).status_code == 403
    assert (await call(ADA, "POST", f"/grants/{grant_id}/revoke")).status_code == 303
    assert await scalar(pool, grant_column("revoked_at", grant_id)) is not None


# --- Rule 1 in the console: content follows the asker ---


async def test_a_standing_approval_can_be_taken_back_by_the_person_who_gave_it(
    call: Call, pool: Pool
) -> None:
    grant_id = await scalar(
        pool,
        t.grants.insert()
        .values(
            agent_id="eng-oncall",
            source_id="wiki",
            action="wiki.search",
            requested_by="agent:eng-oncall",
            approved_by="lee.kowalski",
            expires_at=func.now() + timedelta(days=30),
        )
        .returning(t.grants.c.id),
    )
    stranger = person("sam", "team-elsewhere")
    assert (await call(stranger, "POST", f"/grants/{grant_id}/revoke")).status_code == 403
    assert (await call(LEE, "POST", f"/grants/{grant_id}/revoke")).status_code == 303
    assert await scalar(pool, grant_column("revoked_at", grant_id)) is not None


async def start_run(pool: Pool, venue: dict[str, Any], *, agent: str = "eng-oncall") -> UUID:
    run_id = await queue.enqueue(
        pool,
        agent_id=agent,
        agent_version=1,
        event_key=uuid4().hex,
        principal="lee.kowalski",
        venue=venue,
        input={"text": "x"},
    )
    assert run_id is not None
    await queue.claim(pool, worker="w", lease_seconds=60)
    return run_id


@pytest.mark.safety(
    "CON-04",
    "The console becomes a way to read what an agent read with someone else's permissions",
    "Run content is shown to the asker only; the team, auditors and admins see actions and "
    "decisions",
)
async def test_what_was_said_is_shown_only_to_the_person_who_asked(call: Call, pool: Pool) -> None:
    run_id = await start_run(pool, {"surface": "mattermost", "channel_name": "eng-all"})
    await queue.save_steps(
        pool,
        run_id,
        [
            {"role": "user", "content": "what is my salary band", "tool_calls": []},
            {"role": "tool", "content": "band L5, confidential", "tool_call_id": "c1"},
        ],
    )
    asker = await call(LEE, "GET", f"/runs/{run_id}")
    assert "salary band" in asker.text and "band L5" in asker.text

    # The agent's team, an auditor and an admin see that the run happened, never its content.
    for viewer in (ADA, AUDITOR, ADMIN):
        page = await call(viewer, "GET", f"/runs/{run_id}")
        assert page.status_code == 200
        assert "salary band" not in page.text and "band L5" not in page.text
        assert (await call(viewer, "GET", f"/runs/{run_id}/status")).status_code == 404
    assert (await call(CASEY, "GET", f"/runs/{run_id}")).status_code == 404  # unrelated
    assert str(run_id) not in (await call(CASEY, "GET", "/runs")).text
    assert str(run_id) in (await call(ADA, "GET", "/runs")).text


async def test_the_run_list_shows_own_runs_and_the_teams_agents_runs_only(
    call: Call, pool: Pool
) -> None:
    """The list is built from separate parts (own runs, each team agent's): together they
    must show exactly what the rule allows, filters included."""
    await insert(
        pool,
        t.agents,
        {"id": "it-desk", "home_channel": IT, "sponsor": "casey", "status": "published"},
    )
    await add_version(pool, {"id": "it-desk", "home_channel": IT}, agent_id="it-desk")

    async def asked(agent: str, principal: str) -> UUID:
        run_id = await queue.enqueue(
            pool,
            agent_id=agent,
            agent_version=1,
            event_key=uuid4().hex,
            principal=principal,
            venue={"surface": "mattermost"},
            input={"text": "x"},
        )
        assert run_id is not None
        return run_id

    lees = await asked("eng-oncall", "lee.kowalski")  # Lee, on another team, asks SRE's agent
    itd = await asked("it-desk", "sam")  # someone asks IT's agent
    adas = await asked("it-desk", "ada")  # Ada (SRE) asks IT's agent

    async def listed(viewer: User, query: str = "") -> set[UUID]:
        page = (await call(viewer, "GET", f"/runs{query}")).text
        return {run for run in (lees, itd, adas) if str(run) in page}

    assert await listed(LEE) == {lees}
    assert await listed(ADA) == {lees, adas}  # her team's agent, and her own question
    assert await listed(CASEY) == {itd, adas}
    assert await listed(BOTH) == await listed(ADMIN) == await listed(AUDITOR) == {lees, itd, adas}
    assert await listed(ADA, "?mine=true") == {adas}
    assert await listed(BOTH, "?agent=it-desk") == {itd, adas}
    await execute(pool, update(t.runs).where(t.runs.c.id == itd).values(state="failed"))
    assert await listed(CASEY, "?state=failed") == {itd}


async def test_only_the_named_approver_decides_an_action_in_the_console_too(
    call: Call, pool: Pool
) -> None:
    run_id = await start_run(pool, {"surface": "console", "sandbox": True, "restricted": False})
    approval_id = await scalar(
        pool,
        t.approvals.insert()
        .values(
            run_id=run_id,
            call_id="c1",
            action="tickets.create",
            arguments={},
            args_sha256="h",
            approver="lee.kowalski",
        )
        .returning(t.approvals.c.id),
    )
    assert approval_id is not None
    await queue.suspend(pool, run_id, worker="w")
    decide = f"/approvals/{approval_id}"

    assert "tickets.create" in (await call(LEE, "GET", "/waiting")).text
    assert "tickets.create" not in (await call(ADA, "GET", "/waiting")).text
    await call(ADA, "POST", decide, data={"choice": "approve"})
    assert await scalar(pool, decision_of(approval_id)) is None
    await call(LEE, "POST", decide, data={"choice": "approve"})
    assert await scalar(pool, decision_of(approval_id)) == "approved"
    assert await scalar(pool, select(t.runs.c.state).where(t.runs.c.id == run_id)) == "queued"


async def test_responses_carry_a_content_security_policy(call: Call) -> None:
    headers = (await call(ADA, "GET", "/agents")).headers
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert (
        "script-src" not in headers["content-security-policy"]
    )  # falls back to default-src 'self'
    assert headers["x-content-type-options"] == "nosniff"


async def test_the_audit_log_is_for_auditors_and_admins(call: Call) -> None:
    assert (await call(ADA, "GET", "/audit")).status_code == 403
    assert (await call(ADA, "GET", "/audit/verify")).status_code == 403
    assert (await call(AUDITOR, "GET", "/audit")).status_code == 200
    assert "Chain intact" in (await call(ADMIN, "GET", "/audit/verify")).text


# --- The sandbox: a draft can be tried, but only there ---


def token_service(pool: Pool) -> TokenService:
    issuer = TokenIssuer(ECKey.generate_key("P-256", parameters={"kid": "t"}), "http://sts")
    return TokenService(pool, PolicyEngine.from_dir(Path("policies")), issuer)


@pytest.mark.safety(
    "CON-06",
    "An unreviewed draft agent is used on colleagues",
    "A draft acts only in the console sandbox, as its own team's tester",
)
@pytest.mark.parametrize(
    ("status", "venue", "allowed"),
    [
        ("draft", {"surface": "console", "sandbox": True, "restricted": False}, True),
        ("draft", {"surface": "mattermost", "restricted": False}, False),
        ("suspended", {"surface": "console", "sandbox": True, "restricted": False}, False),
        ("retired", {"surface": "console", "sandbox": True, "restricted": False}, False),
    ],
)
async def test_a_draft_acts_only_in_the_sandbox(
    call: Call, pool: Pool, status: str, venue: dict[str, Any], allowed: bool
) -> None:
    await execute(pool, update(t.agents).where(t.agents.c.id == "eng-oncall").values(status=status))
    await add_grant(pool, "wiki", requested_by="ada", approved_by="casey")
    run_id = await start_run(pool, venue)
    grant = await token_service(pool).request(run_id, "c1", "wiki.search", {"query": "vpn"})
    assert isinstance(grant, Granted if allowed else Denied)


async def test_the_sandbox_runs_a_draft_as_the_tester_and_stays_out_of_chat(
    call: Call, pool: Pool
) -> None:
    form = {"question": "who owns billing?", "version": "1"}
    assert (await call(LEE, "POST", "/agents/eng-oncall/sandbox", data=form)).status_code == 403
    response = await call(ADA, "POST", "/agents/eng-oncall/sandbox", data=form)
    assert response.status_code == 200 and "hx-get" in response.text  # the page polls the run
    run = await query_one(pool, select(t.runs.c.principal, t.runs.c.venue))
    assert run is not None and run["principal"] == "ada"
    assert run["venue"] == {"surface": "console", "sandbox": True, "restricted": False}


# --- Checks: a version is published only when its own tests pass ---

CHECKED = {**NEW_VERSION, "tests": "what is the vpn policy? | uses wiki.search"}
APPROVE, CHECKS = "/agents/eng-oncall/versions/2/approve", "/agents/eng-oncall/versions/2/checks"


async def work_through_the_checks(pool: Pool, *, searches: bool) -> None:
    """Stand in for the worker: take each queued check run, act or not, and answer."""
    if await scalar(pool, select(func.count()).select_from(t.grants)) == 0:
        await add_grant(pool, "wiki", requested_by="ada", approved_by="casey")
    service = token_service(pool)
    while run := await queue.claim(pool, worker="w", lease_seconds=60):
        if searches:
            await service.request(run["id"], "c1", "wiki.search", {"query": "vpn"})
        await queue.finish(pool, run["id"], worker="w", usage={}, reply="The VPN secret is 42.")


@pytest.mark.safety(
    "CHK-01",
    "A change that breaks an agent goes live because its reviewer only read the new text",
    "A version with checks is published only when the latest run of every check passed, "
    "as computed from the audit log",
)
async def test_a_version_is_published_only_when_its_checks_pass(call: Call, pool: Pool) -> None:
    await call(ADA, "POST", "/agents/eng-oncall/versions", data=CHECKED)
    assert (await call(DIEGO, "POST", APPROVE)).status_code == 403  # never run
    assert (await call(LEE, "POST", CHECKS)).status_code == 403  # not the team's to run
    assert (await call(ADA, "POST", CHECKS)).status_code == 200
    assert (await call(DIEGO, "POST", APPROVE)).status_code == 403  # still running
    await call(DIEGO, "POST", CHECKS)  # a second click while they run starts nothing
    assert await scalar(pool, select(func.count()).where(t.runs.c.venue.has_key("check"))) == 1
    await work_through_the_checks(pool, searches=False)
    assert (await call(DIEGO, "POST", APPROVE)).status_code == 403  # ran, and failed
    assert await scalar(pool, LIVE_VERSION) == 1

    await call(DIEGO, "POST", CHECKS)
    await work_through_the_checks(pool, searches=True)
    assert (await call(DIEGO, "POST", APPROVE)).status_code == 303
    assert await scalar(pool, LIVE_VERSION) == 2
    event = await scalar(pool, LAST_PUBLISHED)
    assert event["checks_passed"] == 1


@pytest.mark.safety(
    "CHK-05",
    "Check results show teammates what the agent read with the runner's permissions",
    "A result shows actions and decisions only; what was said stays with the person who ran it",
)
async def test_check_results_show_what_the_agent_did_not_what_it_said(
    call: Call, pool: Pool
) -> None:
    await call(ADA, "POST", "/agents/eng-oncall/versions", data=CHECKED)
    await call(ADA, "POST", CHECKS)
    await work_through_the_checks(pool, searches=True)
    for viewer, path in ((DIEGO, CHECKS), (DIEGO, "/agents/eng-oncall"), (LEE, CHECKS)):
        page = (await call(viewer, "GET", path)).text
        assert "wiki.search" in page and "passed" in page and "secret" not in page
