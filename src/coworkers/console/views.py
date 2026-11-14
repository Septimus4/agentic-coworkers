"""Console pages: the directory, an agent, runs, what is waiting for you, and the audit log.

Every query here is filtered by ``access``: a page shows what the signed-in person may see,
and a control is offered only if they may use it. The same rule is checked again by the
handler that performs the change (``actions.py``).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from coworkers import checks, telemetry
from coworkers.config import get_settings
from coworkers.console import access
from coworkers.console.access import User
from coworkers.console.auth import Viewer, current_user
from coworkers.policy import PolicyEngine, team
from coworkers.policy import Request as PolicyRequest
from coworkers.skills import skills_of
from coworkers.store import audit
from coworkers.store.db import Pool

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


async def fetch(pool: Pool, sql: str, *params: Any) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute(sql, params)  # type: ignore[arg-type]
        return await cur.fetchall()


async def one(pool: Pool, sql: str, *params: Any) -> dict[str, Any]:
    rows = await fetch(pool, sql, *params)
    if not rows:
        raise HTTPException(404, "Not found")
    return rows[0]


async def waiting_for(pool: Pool, user: User) -> dict[str, list[dict[str, Any]]]:
    """Everything that needs this person's decision, in one place."""
    teams = list(user.teams)
    actions = await fetch(
        pool,
        "SELECT a.*, r.agent_id, r.venue FROM approvals a JOIN runs r ON r.id = a.run_id "
        "WHERE a.approver = %s AND a.decision IS NULL AND r.state = 'waiting_approval' "
        "ORDER BY a.created_at",
        user.username,
    )
    grants = await fetch(
        pool,
        "SELECT g.*, s.owner, a.home_channel FROM grants g JOIN sources s ON s.id = g.source_id "
        "JOIN agents a ON a.id = g.agent_id WHERE g.action IS NULL AND g.approved_by IS NULL "
        "AND g.revoked_at IS NULL AND s.owner = ANY(%s) AND g.requested_by <> %s "
        "ORDER BY g.created_at",
        teams,
        user.username,
    )
    versions = await fetch(
        pool,
        "SELECT v.agent_id, v.version, v.created_by, v.created_at, a.home_channel "
        "FROM agent_versions v JOIN agents a ON a.id = v.agent_id "
        "WHERE v.approved_by IS NULL AND a.home_channel = ANY(%s) AND v.created_by <> %s "
        "AND a.status <> 'retired' "
        "AND v.version = (SELECT max(version) FROM agent_versions WHERE agent_id = a.id) "
        "ORDER BY v.created_at",
        teams,
        user.username,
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


# --- Directory ----------------------------------------------------------------------------------

AGENTS = """
SELECT a.id, a.home_channel, a.sponsor, a.status, a.published_version, a.bot_user_id,
       a.provision_error, v.version, v.manifest,
       (SELECT count(*) FROM runs r WHERE r.agent_id = a.id
          AND r.created_at > now() - interval '7 days') AS runs_week,
       (SELECT max(r.created_at) FROM runs r WHERE r.agent_id = a.id) AS last_run
FROM agents a
JOIN LATERAL (SELECT version, manifest FROM agent_versions WHERE agent_id = a.id
              ORDER BY (version = a.published_version) DESC, version DESC LIMIT 1) v ON true
WHERE a.status <> 'retired'
"""


@router.get("/")
async def home() -> Response:
    return RedirectResponse("/agents", status_code=303)


@router.get("/agents")
async def agents(request: Request, user: Viewer, q: str = "", mine: bool = False) -> Response:
    like = f"%{q.strip()}%"
    rows = await fetch(
        pool_of(request),
        AGENTS + "AND (a.id ILIKE %s OR a.home_channel ILIKE %s OR v.manifest->>'display_name' "
        "ILIKE %s OR v.manifest->>'description' ILIKE %s) ORDER BY a.id",
        like,
        like,
        like,
        like,
    )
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
    agent = await one(pool, AGENTS + "AND a.id = %s", agent_id)
    if not access.can_see_agent(user, agent):
        raise HTTPException(404, "Not found")
    return agent


@router.get("/agents/{agent_id}")
async def agent(request: Request, user: Viewer, agent_id: str) -> Response:
    pool = pool_of(request)
    row = await load_agent(pool, user, agent_id)
    versions = await fetch(
        pool, "SELECT * FROM agent_versions WHERE agent_id = %s ORDER BY version DESC", agent_id
    )
    grants = await fetch(
        pool,
        # Rows here are neither revoked nor expired, so "approved" is the same as "in force".
        "SELECT g.*, s.owner, s.manifest, (g.approved_by IS NOT NULL) AS live "
        "FROM grants g JOIN sources s ON s.id = g.source_id "
        "WHERE g.agent_id = %s AND g.revoked_at IS NULL "
        "AND (g.expires_at IS NULL OR g.expires_at > now()) "
        "ORDER BY g.source_id, g.action NULLS FIRST",
        agent_id,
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
    requestable = await fetch(pool, "SELECT id, owner, manifest FROM sources ORDER BY id")
    runs = await fetch(
        pool,
        "SELECT id, principal, state, created_at, usage, venue FROM runs WHERE agent_id = %s "
        "ORDER BY created_at DESC LIMIT 15",
        agent_id,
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
        "SELECT manifest FROM agent_versions WHERE agent_id = %s AND version = %s",
        agent_id,
        version,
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
    rows = await fetch(pool, "SELECT * FROM sources ORDER BY id")
    grants = await fetch(
        pool,
        "SELECT g.*, a.home_channel, (g.approved_by IS NOT NULL) AS live "
        "FROM grants g JOIN agents a ON a.id = g.agent_id WHERE g.revoked_at IS NULL "
        "AND (g.expires_at IS NULL OR g.expires_at > now()) "
        "ORDER BY g.agent_id, g.action NULLS FIRST",
    )
    for source in rows:
        source["grants"] = [
            {**g, "can_revoke": access.can_revoke_grant(user, g, source, g)}
            for g in grants
            if g["source_id"] == source["id"]
        ]
    return await page(request, user, "sources.html", sources=rows)


# --- Runs -------------------------------------------------------------------------------------


@router.get("/runs")
async def runs(
    request: Request, user: Viewer, agent: str = "", state: str = "", mine: bool = False
) -> Response:
    everything = user.is_admin or user.is_auditor
    rows = await fetch(
        pool_of(request),
        "SELECT r.id, r.agent_id, r.principal, r.state, r.created_at, r.finished_at, r.usage, "
        "r.venue, r.error, a.home_channel FROM runs r JOIN agents a ON a.id = r.agent_id "
        "WHERE (%s OR r.principal = %s OR a.home_channel = ANY(%s)) "
        "AND (%s = '' OR r.agent_id = %s) AND (%s = '' OR r.state = %s) "
        "AND (NOT %s OR r.principal = %s) ORDER BY r.created_at DESC LIMIT 100",
        everything,
        user.username,
        list(user.teams),
        agent,
        agent,
        state,
        state,
        mine,
        user.username,
    )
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
    row = await one(
        pool,
        "SELECT r.*, a.home_channel, a.status FROM runs r JOIN agents a ON a.id = r.agent_id "
        "WHERE r.id = %s",
        run_id,
    )
    if not access.can_see_run(user, row, row):
        raise HTTPException(404, "Not found")
    events = await fetch(
        pool,
        "SELECT seq, at, kind, principal, detail FROM audit_events WHERE run_id = %s ORDER BY seq",
        run_id,
    )
    show_content = access.can_see_run_content(user, row)
    steps: list[dict[str, Any]] = []
    answers: list[dict[str, Any]] = []
    if show_content:
        steps = [
            s["message"]
            for s in await fetch(
                pool, "SELECT message FROM run_steps WHERE run_id = %s ORDER BY seq", run_id
            )
            if s["message"]["role"] != "system"
        ]
        answers = await fetch(
            pool,
            "SELECT payload, created_at FROM outbox WHERE run_id = %s AND kind = 'reply' "
            "ORDER BY id",
            run_id,
        )
    venue = row["venue"]
    # The other runs of the same request: who consulted this agent, and whom it consulted.
    consulted = await fetch(
        pool,
        "SELECT id, agent_id, state FROM runs WHERE venue->>'parent_run' = %s ORDER BY created_at",
        str(run_id),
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
    row = await one(pool, "SELECT * FROM runs WHERE id = %s", run_id)
    if not access.can_see_run_content(user, row):
        raise HTTPException(404, "Not found")
    answers = await fetch(
        pool, "SELECT payload FROM outbox WHERE run_id = %s AND kind = 'reply' ORDER BY id", run_id
    )
    events = await fetch(
        pool,
        "SELECT kind, detail FROM audit_events WHERE run_id = %s AND kind = 'decision' "
        "ORDER BY seq",
        run_id,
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
    events = await fetch(
        pool,
        "SELECT seq, at, kind, principal, agent_id, run_id, detail, hash FROM audit_events "
        "WHERE (%s = '' OR kind = %s) AND (%s = '' OR agent_id = %s) "
        "AND (%s = '' OR principal = %s) ORDER BY seq DESC LIMIT 200",
        kind,
        kind,
        agent,
        agent,
        principal,
        principal,
    )
    kinds = await fetch(
        pool, "SELECT kind, count(*) AS n FROM audit_events GROUP BY kind ORDER BY kind"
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
    total = (await one(pool, "SELECT count(*) AS n FROM audit_events"))["n"]
    if broken is None:
        text = f'<span class="chip allow">Chain intact</span> {total} events verified just now.'
    else:
        text = f'<span class="chip deny">Chain broken</span> First mismatch at event {broken}.'
    return Response(text, media_type="text/html")
