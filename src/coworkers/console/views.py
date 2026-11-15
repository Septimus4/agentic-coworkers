"""Console pages: the directory, an agent, runs, what is waiting for you, and the audit log.

Every query here is filtered by ``access``: a page shows what the signed-in person may see,
and a control is offered only if they may use it. The same rule is checked again by the
handler that performs the change (``actions.py``).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Executable, and_, func, or_, select, true, union

from coworkers import checks, telemetry
from coworkers.config import get_settings
from coworkers.console import access
from coworkers.console.access import User
from coworkers.console.auth import Viewer, current_user
from coworkers.policy import PolicyEngine, team
from coworkers.policy import Request as PolicyRequest
from coworkers.skills import skills_of
from coworkers.store import audit
from coworkers.store import tables as t
from coworkers.store.db import Pool, fetch_all

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
STATIC = Path(__file__).parent / "static"

EFFECTS = {"allow": "Allowed", "ask": "Needs a person", "deny": "Forbidden"}


def _ago(value: datetime | None) -> str:
    if value is None:
        return "never"
    seconds = int((datetime.now(UTC) - value).total_seconds())
    if seconds < 0:
        seconds = -seconds
        suffix = "from now"
    else:
        suffix = "ago"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "min")):
        if seconds >= size:
            count = seconds // size
            return f"{count} {unit}{'s' if count != 1 and unit != 'min' else ''} {suffix}"
    return "just now"


templates.env.filters["ago"] = _ago
templates.env.filters["effect"] = lambda value: EFFECTS.get(str(value), str(value))
templates.env.filters["pretty"] = lambda value: json.dumps(value, indent=2, ensure_ascii=False)


def pool_of(request: Request) -> Pool:
    return request.app.state.pool


async def fetch(pool: Pool, stmt: Executable) -> list[dict[str, Any]]:
    async with pool.begin() as conn:
        return await fetch_all(conn, stmt)


async def one(pool: Pool, stmt: Executable) -> dict[str, Any]:
    rows = await fetch(pool, stmt)
    if not rows:
        raise HTTPException(404, "Not found")
    return rows[0]


async def waiting_for(pool: Pool, user: User) -> dict[str, list[dict[str, Any]]]:
    """Everything that needs this person's decision, in one place."""
    teams = list(user.teams)
    a, g, r, v = t.agents, t.grants, t.runs, t.agent_versions
    actions = await fetch(
        pool,
        select(t.approvals, r.c.agent_id, r.c.venue)
        .join(r, r.c.id == t.approvals.c.run_id)
        .where(
            t.approvals.c.approver == user.username,
            t.approvals.c.decision.is_(None),
            r.c.state == "waiting_approval",
        )
        .order_by(t.approvals.c.created_at),
    )
    grants = await fetch(
        pool,
        select(g, t.sources.c.owner, a.c.home_channel)
        .join(t.sources, t.sources.c.id == g.c.source_id)
        .join(a, a.c.id == g.c.agent_id)
        .where(
            g.c.action.is_(None),
            g.c.approved_by.is_(None),
            g.c.revoked_at.is_(None),
            t.sources.c.owner.in_(teams),
            g.c.requested_by != user.username,
        )
        .order_by(g.c.created_at),
    )
    newest = v.alias("newest")
    latest = select(func.max(newest.c.version)).where(newest.c.agent_id == a.c.id)
    versions = await fetch(
        pool,
        select(v.c.agent_id, v.c.version, v.c.created_by, v.c.created_at, a.c.home_channel)
        .join(a, a.c.id == v.c.agent_id)
        .where(
            v.c.approved_by.is_(None),
            a.c.home_channel.in_(teams),
            v.c.created_by != user.username,
            a.c.status != "retired",
            v.c.version == latest.scalar_subquery(),
        )
        .order_by(v.c.created_at),
    )
    return {"actions": actions, "grants": grants, "versions": versions}


async def page(request: Request, user: User, name: str, **context: Any) -> Response:
    waiting = context.pop("waiting", None) or await waiting_for(pool_of(request), user)
    return templates.TemplateResponse(
        request,
        name,
        {
            "user": user,
            "waiting": waiting,
            "waiting_count": sum(len(items) for items in waiting.values()),
            "flash": request.session.pop("flash", None),
            "can_see_audit": access.can_see_audit(user),
            "has_help": get_settings().help_dir.is_dir(),
            **context,
        },
    )


async def error(request: Request, status: int, title: str, message: str) -> Response:
    """An error as a console page for a signed-in browser, and as plain JSON otherwise."""
    wants_html = "text/html" in request.headers.get("accept", "")
    try:
        user = await current_user(request) if wants_html else None
    except Exception:  # noqa: BLE001 - not signed in: fall back to the plain form
        user = None
    if user is None:
        return JSONResponse({"detail": message}, status_code=status)
    response = await page(request, user, "error.html", title=title, message=message)
    response.status_code = status
    return response


def _unexpired() -> Any:
    """Grants neither revoked nor expired (approved or still waiting)."""
    g = t.grants
    return and_(
        g.c.revoked_at.is_(None), or_(g.c.expires_at.is_(None), g.c.expires_at > func.now())
    )


# --- Directory ----------------------------------------------------------------------------------


def agents_listed() -> Any:
    """Agents that are not retired, each with its published version (or its newest draft) and
    how much it was used."""
    a, r, v = t.agents, t.runs, t.agent_versions
    shown = (
        select(v.c.version, v.c.manifest)
        .where(v.c.agent_id == a.c.id)
        .order_by((v.c.version == a.c.published_version).desc(), v.c.version.desc())
        .limit(1)
        .lateral("v")
    )
    runs_week = (
        select(func.count())
        .where(r.c.agent_id == a.c.id, r.c.created_at > func.now() - timedelta(days=7))
        .scalar_subquery()
    )
    last_run = select(func.max(r.c.created_at)).where(r.c.agent_id == a.c.id).scalar_subquery()
    return (
        select(
            a.c.id,
            a.c.home_channel,
            a.c.sponsor,
            a.c.status,
            a.c.published_version,
            a.c.bot_user_id,
            a.c.provision_error,
            shown.c.version,
            shown.c.manifest,
            runs_week.label("runs_week"),
            last_run.label("last_run"),
        )
        .select_from(a.join(shown, true()))
        .where(a.c.status != "retired")
    ), shown


@router.get("/")
async def home() -> Response:
    return RedirectResponse("/agents", status_code=303)


@router.get("/agents")
async def agents(request: Request, user: Viewer, q: str = "", mine: bool = False) -> Response:
    like = f"%{q.strip()}%"
    listed, shown = agents_listed()
    a = t.agents
    matching = listed.where(
        or_(
            a.c.id.ilike(like),
            a.c.home_channel.ilike(like),
            shown.c.manifest["display_name"].astext.ilike(like),
            shown.c.manifest["description"].astext.ilike(like),
        )
    ).order_by(a.c.id)
    rows = await fetch(pool_of(request), matching)
    visible = [
        a for a in rows if access.can_see_agent(user, a) and (not mine or access.on_team(user, a))
    ]
    return await page(request, user, "agents.html", agents=visible, q=q, mine=mine)


def permissions(
    engine: PolicyEngine,
    agent_id: str,
    sources: list[dict[str, Any]],
    standing: set[str],
    manifest: dict[str, Any],
) -> list[dict[str, Any]]:
    """Rule 2 as a table: what this agent may do, per action, and which policy says so."""
    rows = []
    own = team.policies(agent_id, manifest)
    for source in sources:
        manifest = source["manifest"]
        for tool in manifest.get("tools", []):
            action = f"{source['id']}.{tool['name']}"
            writes = tool["name"] not in manifest.get("read_actions", [])
            decision = engine.decide(
                PolicyRequest(
                    agent=agent_id,
                    action=action,
                    resource_type="Source",
                    resource_id=source["id"],
                    context={
                        "venue_restricted": False,
                        "data_class": manifest.get("data_class", "restricted"),
                        "agent_active": True,
                        "grant_active": True,
                        "delegated": False,
                        "writes": writes,
                    },
                ),
                standing=action in standing,
                team=own,
            )
            rows.append(
                {
                    "action": action,
                    "description": tool.get("description", "").split("\n")[0],
                    "effect": decision.effect.value,
                    "policies": decision.policies,
                    "standing": action in standing,
                    "writes": writes,
                }
            )
    return rows


async def load_agent(pool: Pool, user: User, agent_id: str) -> dict[str, Any]:
    listed, _ = agents_listed()
    agent = await one(pool, listed.where(t.agents.c.id == agent_id))
    if not access.can_see_agent(user, agent):
        raise HTTPException(404, "Not found")
    return agent


@router.get("/agents/{agent_id}")
async def agent(request: Request, user: Viewer, agent_id: str) -> Response:
    pool = pool_of(request)
    row = await load_agent(pool, user, agent_id)
    versions = await fetch(
        pool,
        select(t.agent_versions)
        .where(t.agent_versions.c.agent_id == agent_id)
        .order_by(t.agent_versions.c.version.desc()),
    )
    g = t.grants
    grants = await fetch(
        pool,
        # Rows here are neither revoked nor expired, so "approved" is the same as "in force".
        select(
            g, t.sources.c.owner, t.sources.c.manifest, g.c.approved_by.is_not(None).label("live")
        )
        .join(t.sources, t.sources.c.id == g.c.source_id)
        .where(g.c.agent_id == agent_id, _unexpired())
        .order_by(g.c.source_id, g.c.action.asc().nulls_first()),
    )
    live_sources = [
        {"id": g["source_id"], "manifest": g["manifest"]}
        for g in grants
        if g["live"] and g["action"] is None
    ]
    # Standing approvals are personal: the table shows what holds for the person looking.
    standing = {
        g["action"]
        for g in grants
        if g["live"] and g["action"] and g["approved_by"] == user.username
    }
    held = {g["source_id"] for g in grants if g["action"] is None}
    requestable = await fetch(
        pool,
        select(t.sources.c.id, t.sources.c.owner, t.sources.c.manifest).order_by(t.sources.c.id),
    )
    r = t.runs
    runs = await fetch(
        pool,
        select(r.c.id, r.c.principal, r.c.state, r.c.created_at, r.c.usage, r.c.venue)
        .where(r.c.agent_id == agent_id)
        .order_by(r.c.created_at.desc())
        .limit(15),
    )
    on_team = access.on_team(user, row)
    latest = versions[0]
    return await page(
        request,
        user,
        "agent.html",
        agent=row,
        manifest=row["manifest"],
        versions=versions,
        latest=latest,
        pending=latest if latest["approved_by"] is None else None,
        report=await checks.report(pool, agent_id, latest["version"], latest["manifest"]),
        grants=grants,
        permissions=permissions(
            request.app.state.engine, agent_id, live_sources, standing, row["manifest"]
        ),
        requestable=[s for s in requestable if s["id"] not in held],
        runs=[r for r in runs if access.can_see_run(user, r, row)],
        can={
            "edit": access.can_edit_agent(user, row),
            "approve": access.can_approve_version(user, row, latest),
            "suspend": row["status"] == "published" and access.can_suspend_agent(user, row),
            "resume": row["status"] == "suspended" and access.can_resume_agent(user, row),
            "request": access.can_request_grant(user, row),
            "revoke": lambda grant: access.can_revoke_grant(user, row, grant, grant),
            "sandbox": on_team,
        },
        chat_url=get_settings().mattermost_public_url,
        skills=skills_of(row["manifest"]),
    )


@router.get("/agents/{agent_id}/versions/{version}/checks")
async def check_results(request: Request, user: Viewer, agent_id: str, version: int) -> Response:
    """Polled while a version's checks are running. Shows what the agent did, to anyone who
    may see the agent; what it said stays on the run page of the person who ran them."""
    pool = pool_of(request)
    row = await load_agent(pool, user, agent_id)
    found = await one(
        pool,
        select(t.agent_versions.c.manifest).where(
            t.agent_versions.c.agent_id == agent_id, t.agent_versions.c.version == version
        ),
    )
    report = await checks.report(pool, agent_id, version, found["manifest"])
    return templates.TemplateResponse(
        request,
        "_checks.html",
        {"agent": row, "report": report, "can_run": access.can_edit_agent(user, row)},
        # Once the last check has finished, the page reloads: the outcome decides whether the
        # version can be approved, which is shown elsewhere on it.
        headers=None if report.running else {"HX-Refresh": "true"},
    )


# --- Sources ------------------------------------------------------------------------------------


@router.get("/sources")
async def sources(request: Request, user: Viewer) -> Response:
    pool = pool_of(request)
    rows = await fetch(pool, select(t.sources).order_by(t.sources.c.id))
    g, a = t.grants, t.agents
    grants = await fetch(
        pool,
        select(g, a.c.home_channel, g.c.approved_by.is_not(None).label("live"))
        .join(a, a.c.id == g.c.agent_id)
        .where(_unexpired())
        .order_by(g.c.agent_id, g.c.action.asc().nulls_first()),
    )
    for source in rows:
        source["grants"] = [
            {**g, "can_revoke": access.can_revoke_grant(user, g, source, g)}
            for g in grants
            if g["source_id"] == source["id"]
        ]
    return await page(request, user, "sources.html", sources=rows)


# --- Runs -------------------------------------------------------------------------------------


def runs_listed(
    user: User,
    team_agents: list[str],
    *,
    agent: str = "",
    state: str = "",
    mine: bool = False,
) -> Any:
    """The newest 100 runs this person may see: their own and those of ``team_agents``, the
    agents of their teams (everyone's for an admin or auditor).

    Each part is read newest first through its own index and stops at 100, so the page costs
    the same with a year of history as with none. Asked as one condition ("mine or my teams'")
    Postgres walks all runs newest first and keeps the few that match, which for a person
    whose teams' agents are rarely used is the whole table: seconds at 15 million runs
    (docs/BENCHMARK.md). The agents are named rather than joined for the same reason: the
    planner then knows how many runs each one has.
    """
    r, a = t.runs, t.agents
    columns = (
        r.c.id,
        r.c.agent_id,
        r.c.principal,
        r.c.state,
        r.c.created_at,
        r.c.finished_at,
        r.c.usage,
        r.c.venue,
        r.c.error,
        a.c.home_channel,
    )
    chosen = [r.c.agent_id == agent] if agent else []
    chosen += [r.c.state == state] if state else []

    def newest(*where: Any) -> Any:
        return (
            select(*columns)
            .join(a, a.c.id == r.c.agent_id)
            .where(*where, *chosen)
            .order_by(r.c.created_at.desc())
            .limit(100)
        )

    own = newest(r.c.principal == user.username)
    if user.is_admin or user.is_auditor or mine:
        return own if mine else newest()
    parts = [own, *(newest(r.c.agent_id == team_agent) for team_agent in team_agents)]
    both = union(*parts).subquery("visible")
    return select(both).order_by(both.c.created_at.desc()).limit(100)


@router.get("/runs")
async def runs(
    request: Request, user: Viewer, agent: str = "", state: str = "", mine: bool = False
) -> Response:
    pool = pool_of(request)
    team_agents = await fetch(
        pool, select(t.agents.c.id).where(t.agents.c.home_channel.in_(list(user.teams)))
    )
    listed = runs_listed(
        user, [row["id"] for row in team_agents], agent=agent, state=state, mine=mine
    )
    rows = await fetch(pool, listed)
    return await page(request, user, "runs.html", runs=rows, agent=agent, state=state, mine=mine)


def trace_url(trace_context: dict[str, Any]) -> str | None:
    trace_id = telemetry.trace_id(trace_context)
    if trace_id is None:
        return None
    panes = {
        "a": {
            "datasource": "tempo",
            "queries": [{"refId": "A", "queryType": "traceql", "query": trace_id}],
            "range": {"from": "now-7d", "to": "now"},
        }
    }
    return f"{get_settings().grafana_url}/explore?schemaVersion=1&panes={quote(json.dumps(panes))}"


@router.get("/runs/{run_id}")
async def run(request: Request, user: Viewer, run_id: UUID) -> Response:
    pool = pool_of(request)
    r, a = t.runs, t.agents
    row = await one(
        pool,
        select(r, a.c.home_channel, a.c.status)
        .join(a, a.c.id == r.c.agent_id)
        .where(r.c.id == run_id),
    )
    if not access.can_see_run(user, row, row):
        raise HTTPException(404, "Not found")
    e = t.audit_events
    events = await fetch(
        pool,
        select(e.c.seq, e.c.at, e.c.kind, e.c.principal, e.c.detail)
        .where(e.c.run_id == run_id)
        .order_by(e.c.seq),
    )
    show_content = access.can_see_run_content(user, row)
    steps: list[dict[str, Any]] = []
    answers: list[dict[str, Any]] = []
    if show_content:
        steps = [
            s["message"]
            for s in await fetch(
                pool,
                select(t.run_steps.c.message)
                .where(t.run_steps.c.run_id == run_id)
                .order_by(t.run_steps.c.seq),
            )
            if s["message"]["role"] != "system"
        ]
        answers = await fetch(
            pool,
            select(t.outbox.c.payload, t.outbox.c.created_at)
            .where(t.outbox.c.run_id == run_id, t.outbox.c.kind == "reply")
            .order_by(t.outbox.c.id),
        )
    venue = row["venue"]
    # The other runs of the same request: who consulted this agent, and whom it consulted.
    consulted = await fetch(
        pool,
        select(r.c.id, r.c.agent_id, r.c.state)
        .where(r.c.venue["parent_run"].astext == str(run_id))
        .order_by(r.c.created_at),
    )
    thread = None
    if venue.get("surface") == "mattermost" and venue.get("post_id"):
        thread = f"{get_settings().mattermost_public_url}/foo/pl/{venue['post_id']}"
    return await page(
        request,
        user,
        "run.html",
        run=row,
        events=events,
        steps=steps,
        answers=answers,
        show_content=show_content,
        trace_url=trace_url(row["trace_context"]),
        thread_url=thread,
        consulted=consulted,
    )


@router.get("/runs/{run_id}/status")
async def run_status(request: Request, user: Viewer, run_id: UUID) -> Response:
    """Polled by the sandbox while a test run is in progress. The asker's own run only."""
    pool = pool_of(request)
    row = await one(pool, select(t.runs).where(t.runs.c.id == run_id))
    if not access.can_see_run_content(user, row):
        raise HTTPException(404, "Not found")
    answers = await fetch(
        pool,
        select(t.outbox.c.payload)
        .where(t.outbox.c.run_id == run_id, t.outbox.c.kind == "reply")
        .order_by(t.outbox.c.id),
    )
    e = t.audit_events
    events = await fetch(
        pool,
        select(e.c.kind, e.c.detail)
        .where(e.c.run_id == run_id, e.c.kind == "decision")
        .order_by(e.c.seq),
    )
    return templates.TemplateResponse(
        request, "_sandbox_run.html", {"run": row, "answers": answers, "events": events}
    )


# --- Waiting for you ------------------------------------------------------------------------------


@router.get("/waiting")
async def waiting(request: Request, user: Viewer) -> Response:
    items = await waiting_for(pool_of(request), user)
    return await page(request, user, "waiting.html", waiting=items, items=items)


# --- Audit ----------------------------------------------------------------------------------------


@router.get("/audit")
async def audit_log(
    request: Request, user: Viewer, kind: str = "", agent: str = "", principal: str = ""
) -> Response:
    if not access.can_see_audit(user):
        raise HTTPException(403, "The audit log is open to auditors and platform admins.")
    pool = pool_of(request)
    e = t.audit_events
    recent = (
        select(
            e.c.seq, e.c.at, e.c.kind, e.c.principal, e.c.agent_id, e.c.run_id, e.c.detail, e.c.hash
        )
        .order_by(e.c.seq.desc())
        .limit(200)
    )
    for column, wanted in ((e.c.kind, kind), (e.c.agent_id, agent), (e.c.principal, principal)):
        if wanted:
            recent = recent.where(column == wanted)
    events = await fetch(pool, recent)
    kinds = await fetch(
        pool, select(e.c.kind, func.count().label("n")).group_by(e.c.kind).order_by(e.c.kind)
    )
    return await page(
        request,
        user,
        "audit.html",
        events=events,
        kinds=kinds,
        kind=kind,
        agent=agent,
        principal=principal,
    )


@router.get("/audit/verify")
async def audit_verify(request: Request, user: Viewer) -> Response:
    """Recompute the hash chain over the whole log."""
    if not access.can_see_audit(user):
        raise HTTPException(403, "Not allowed")
    pool = pool_of(request)
    broken = await audit.verify(pool)
    total = (await one(pool, select(func.count().label("n")).select_from(t.audit_events)))["n"]
    if broken is None:
        text = f'<span class="chip allow">Chain intact</span> {total} events verified just now.'
    else:
        text = f'<span class="chip deny">Chain broken</span> First mismatch at event {broken}.'
    return Response(text, media_type="text/html")
