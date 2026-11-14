"""Console actions: everything that changes state.

Each handler takes ``acting_user`` (a session plus its CSRF token), loads the records, checks
the rule in ``access`` again, makes the change and writes an audit event in one transaction,
then redirects back with a one-line notice.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import yaml
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from psycopg.types.json import Jsonb

from coworkers import approvals, checks, telemetry
from coworkers.config import get_settings
from coworkers.console import access
from coworkers.console.access import User
from coworkers.console.auth import Actor, Forbidden, Viewer
from coworkers.console.views import fetch, load_agent, one, page, pool_of, templates
from coworkers.policy import team
from coworkers.skills import as_lines, parse_lines, slug
from coworkers.store import audit, queue

router = APIRouter()

AGENT_ID = re.compile(r"^[a-z][a-z0-9-]{2,21}$")
GRANT_DAYS = (30, 90, 365)
TEMPLATES: dict[str, dict[str, Any]] = yaml.safe_load(
    (Path(__file__).parent / "agent_templates.yaml").read_text()
)


def back(request: Request, to: str, notice: str) -> Response:
    request.session["flash"] = notice
    return RedirectResponse(to, status_code=303)


def require(allowed: bool, why: str) -> None:
    if not allowed:
        raise Forbidden(why)


# --- Actions an agent wants to take in your name -------------------------------------------------


@router.post("/approvals/{approval_id}")
async def decide_action(
    request: Request,
    user: Actor,
    approval_id: UUID,
    choice: Annotated[Literal["approve", "approve_30d", "decline"], Form()],
) -> Response:
    # The same decision path as a button in chat: only the named approver is accepted.
    outcome = await approvals.decide(pool_of(request), approval_id, choice, user.username)
    return back(request, "/waiting", outcome.message.replace("`", ""))


# --- Access to sources ----------------------------------------------------------------------------


@router.post("/agents/{agent_id}/grants")
async def request_grant(
    request: Request,
    user: Actor,
    agent_id: str,
    source_id: Annotated[str, Form()],
    note: Annotated[str, Form()] = "",
) -> Response:
    pool = pool_of(request)
    agent = await load_agent(pool, user, agent_id)
    require(access.can_request_grant(user, agent), "Only the agent's team can ask for access.")
    await _request_grant(pool, user, agent_id, source_id, note)
    return back(request, f"/agents/{agent_id}", f"Asked the owners of {source_id} for access.")


async def _request_grant(pool: Any, user: User, agent_id: str, source_id: str, note: str) -> None:
    await one(pool, "SELECT id FROM sources WHERE id = %s", source_id)
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "INSERT INTO grants (agent_id, source_id, requested_by, note) "
            "SELECT %s, %s, %s, %s WHERE NOT EXISTS (SELECT 1 FROM grants WHERE agent_id = %s "
            "AND source_id = %s AND action IS NULL AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > now())) RETURNING id",
            (agent_id, source_id, user.username, note.strip()[:500], agent_id, source_id),
        )
        row = await cur.fetchone()
        if row:
            await audit.append(
                conn,
                "grant.requested",
                principal=user.username,
                agent_id=agent_id,
                detail={"grant_id": str(row["id"]), "source": source_id},
            )


async def _grant(
    pool: Any, grant_id: UUID
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    grant = await one(pool, "SELECT * FROM grants WHERE id = %s", grant_id)
    source = await one(pool, "SELECT * FROM sources WHERE id = %s", grant["source_id"])
    agent = await one(pool, "SELECT * FROM agents WHERE id = %s", grant["agent_id"])
    return grant, source, agent


@router.post("/grants/{grant_id}/decide")
async def decide_grant(
    request: Request,
    user: Actor,
    grant_id: UUID,
    choice: Annotated[Literal["approve", "decline"], Form()],
    days: Annotated[int, Form()] = 90,
) -> Response:
    pool = pool_of(request)
    grant, source, _ = await _grant(pool, grant_id)
    require(
        access.can_decide_grant(user, source, grant),
        f"Access to {source['id']} is decided by a member of {source['owner']} other than "
        "the person who asked.",
    )
    if days not in GRANT_DAYS:
        raise HTTPException(400, "Unknown duration")
    async with pool.connection() as conn, conn.transaction():
        if choice == "approve":
            # Access always expires; renewing it is a decision someone makes again.
            await conn.execute(
                "UPDATE grants SET approved_by = %s, decided_at = now(), "
                "expires_at = now() + make_interval(days => %s) WHERE id = %s "
                "AND approved_by IS NULL AND revoked_at IS NULL",
                (user.username, days, grant_id),
            )
        else:
            await conn.execute(
                "UPDATE grants SET revoked_at = now(), decided_at = now() WHERE id = %s "
                "AND approved_by IS NULL",
                (grant_id,),
            )
        await audit.append(
            conn,
            f"grant.{'approved' if choice == 'approve' else 'declined'}",
            principal=user.username,
            agent_id=grant["agent_id"],
            detail={
                "grant_id": str(grant_id),
                "source": source["id"],
                "days": days if choice == "approve" else None,
            },
        )
    done = f"approved for {days} days" if choice == "approve" else "declined"
    return back(
        request,
        "/waiting",
        f"Access of {grant['agent_id']} to {source['id']}: {done}.",
    )


@router.post("/grants/{grant_id}/revoke")
async def revoke_grant(request: Request, user: Actor, grant_id: UUID) -> Response:
    pool = pool_of(request)
    grant, source, agent = await _grant(pool, grant_id)
    require(
        access.can_revoke_grant(user, agent, source, grant),
        "Access can be ended by the agent's team, the source's owners or a platform admin.",
    )
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            "UPDATE grants SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL",
            (grant_id,),
        )
        await audit.append(
            conn,
            "grant.revoked",
            principal=user.username,
            agent_id=grant["agent_id"],
            detail={"grant_id": str(grant_id), "source": source["id"], "action": grant["action"]},
        )
    what = grant["action"] or source["id"]
    return back(request, f"/agents/{grant['agent_id']}", f"Ended access to {what}.")


# --- Agents: create, change, approve, suspend -----------------------------------------------------


def _lines(value: str) -> list[str]:
    return [
        item for item in (part.strip().lstrip("#") for part in re.split(r"[,\s]+", value)) if item
    ]


@router.get("/agents/new/start")
async def new_agent(request: Request, user: Viewer) -> Response:
    sources = await fetch(pool_of(request), "SELECT id, owner, manifest FROM sources ORDER BY id")
    return await page(request, user, "agent_new.html", agent_templates=TEMPLATES, sources=sources)


@router.post("/agents")
async def create_agent(
    request: Request,
    user: Actor,
    agent_id: Annotated[str, Form()],
    team: Annotated[str, Form()],
    template: Annotated[str, Form()],
    sources: Annotated[list[str] | None, Form()] = None,
) -> Response:
    pool = pool_of(request)
    require(team in user.teams, "You can create an agent only for a team you are on.")
    if not AGENT_ID.fullmatch(agent_id):
        return back(
            request,
            "/agents/new/start",
            "The name must be 3 to 22 characters: lowercase letters, digits and dashes.",
        )
    chosen = TEMPLATES.get(template)
    if chosen is None:
        raise HTTPException(400, "Unknown template")
    manifest = {
        "id": agent_id,
        "display_name": agent_id.replace("-", " ").title(),
        "description": chosen["description"],
        "home_channel": team,
        "sponsor": user.username,
        "model": "default",
        "channels": [],
        "instructions": chosen["instructions"],
        "skills": [{"id": slug(s["label"]), **s} for s in chosen.get("skills", [])],
        "checks": chosen.get("checks", []),
    }
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "INSERT INTO agents (id, home_channel, sponsor) VALUES (%s, %s, %s) "
            "ON CONFLICT (id) DO NOTHING RETURNING id",
            (agent_id, team, user.username),
        )
        if await cur.fetchone() is None:
            request.session["flash"] = f"The name {agent_id} is taken."
            return RedirectResponse("/agents/new/start", status_code=303)
        await conn.execute(
            "INSERT INTO agent_versions (agent_id, version, manifest, created_by) "
            "VALUES (%s, 1, %s, %s)",
            (agent_id, Jsonb(manifest), user.username),
        )
        await audit.append(
            conn,
            "agent.created",
            principal=user.username,
            agent_id=agent_id,
            detail={"team": team, "template": template, "version": 1},
        )
    for source_id in sources or []:
        await _request_grant(
            pool, user, agent_id, source_id, f"New agent from the {template} template"
        )
    return back(
        request,
        f"/agents/{agent_id}",
        f"Created {agent_id} as a draft. It goes live once a teammate approves it.",
    )


@router.get("/agents/{agent_id}/edit")
async def edit_agent(request: Request, user: Viewer, agent_id: str) -> Response:
    pool = pool_of(request)
    agent = await load_agent(pool, user, agent_id)
    require(access.can_edit_agent(user, agent), "Only the agent's team can change it.")
    latest = await one(
        pool,
        "SELECT * FROM agent_versions WHERE agent_id = %s ORDER BY version DESC LIMIT 1",
        agent_id,
    )
    sources = await fetch(
        pool,
        "SELECT s.id, s.manifest FROM sources s WHERE EXISTS (SELECT 1 FROM grants g WHERE "
        "g.source_id = s.id AND g.agent_id = %s AND g.action IS NULL AND g.revoked_at IS NULL "
        "AND (g.expires_at IS NULL OR g.expires_at > now())) ORDER BY s.id",
        agent_id,
    )
    settings = get_settings()
    return await page(
        request,
        user,
        "agent_edit.html",
        agent=agent,
        manifest=latest["manifest"],
        skill_lines=as_lines(latest["manifest"]),
        check_lines=checks.as_lines(latest["manifest"]),
        models=["default", *sorted(settings.model_aliases)],
        max_steps=settings.run_max_steps,
        choices=team.choices(latest["manifest"]),
        actions=[
            {
                "name": f"{s['id']}.{t['name']}",
                "description": t.get("description", "").split("\n")[0],
                "writes": t["name"] not in s["manifest"].get("read_actions", []),
            }
            for s in sources
            for t in s["manifest"].get("tools", [])
        ],
    )


@router.post("/agents/{agent_id}/versions")
async def create_version(
    request: Request,
    user: Actor,
    agent_id: str,
    display_name: Annotated[str, Form()],
    description: Annotated[str, Form()],
    instructions: Annotated[str, Form()],
    channels: Annotated[str, Form()] = "",
    skills: Annotated[str, Form()] = "",
    tests: Annotated[str, Form()] = "",
    model: Annotated[str, Form()] = "default",
    max_steps: Annotated[int, Form()] = 12,
) -> Response:
    pool = pool_of(request)
    agent = await load_agent(pool, user, agent_id)
    require(access.can_edit_agent(user, agent), "Only the agent's team can change it.")
    settings = get_settings()
    # One form field per action, "permission:<action>"; anything but a known choice means
    # "as the platform decides" and is not stored.
    form = await request.form()
    permissions = team.choices(
        {
            "permissions": {
                key.removeprefix("permission:"): value
                for key, value in form.items()
                if key.startswith("permission:")
            }
        }
    )
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "SELECT version, manifest FROM agent_versions WHERE agent_id = %s "
            "ORDER BY version DESC LIMIT 1 FOR UPDATE",
            (agent_id,),
        )
        latest = await cur.fetchone()
        assert latest is not None
        manifest = {
            **latest["manifest"],
            "display_name": display_name.strip()[:64],
            "description": description.strip()[:300],
            "instructions": instructions.strip()[:8000],
            "channels": _lines(channels)[:20],
            "skills": parse_lines(skills),
            "checks": checks.parse_lines(tests),
            "model": model if model in settings.model_aliases else "default",
            "limits": {"max_steps": max(1, min(max_steps, settings.run_max_steps))},
            "permissions": permissions,
        }
        if manifest == latest["manifest"]:
            return back(request, f"/agents/{agent_id}", "Nothing changed.")
        version = latest["version"] + 1
        # Versions are immutable: a change is always a new one, and the old ones stay.
        await conn.execute(
            "INSERT INTO agent_versions (agent_id, version, manifest, created_by) "
            "VALUES (%s, %s, %s, %s)",
            (agent_id, version, Jsonb(manifest), user.username),
        )
        await audit.append(
            conn,
            "agent.version",
            principal=user.username,
            agent_id=agent_id,
            detail={"version": version},
        )
    return back(
        request,
        f"/agents/{agent_id}",
        f"Saved version {version}. It goes live once a teammate approves it.",
    )


@router.post("/agents/{agent_id}/versions/{version}/approve")
async def approve_version(request: Request, user: Actor, agent_id: str, version: int) -> Response:
    pool = pool_of(request)
    agent = await load_agent(pool, user, agent_id)
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "SELECT * FROM agent_versions WHERE agent_id = %s ORDER BY version DESC LIMIT 1 "
            "FOR UPDATE",
            (agent_id,),
        )
        latest = await cur.fetchone()
        assert latest is not None
        if latest["version"] != version:
            return back(request, f"/agents/{agent_id}", "A newer version exists; review that one.")
        require(
            access.can_approve_version(user, agent, latest),
            "A version is approved by a second member of the agent's team, not its author.",
        )
        report = await checks.report(pool, agent_id, version, latest["manifest"])
        require(report.passed, "A version is published only when its checks have passed.")
        await conn.execute(
            "UPDATE agent_versions SET approved_by = %s, approved_at = now() "
            "WHERE agent_id = %s AND version = %s",
            (user.username, agent_id, version),
        )
        # Approval publishes. A suspended agent stays suspended until someone resumes it.
        await conn.execute(
            "UPDATE agents SET published_version = %s, "
            "status = CASE WHEN status = 'draft' THEN 'published' ELSE status END WHERE id = %s",
            (version, agent_id),
        )
        await audit.append(
            conn,
            "agent.published",
            principal=user.username,
            agent_id=agent_id,
            detail={
                "version": version,
                "author": latest["created_by"],
                "checks_passed": len(report.results),
            },
        )
    return back(request, f"/agents/{agent_id}", f"Version {version} is approved and live.")


@router.post("/agents/{agent_id}/status")
async def set_status(
    request: Request,
    user: Actor,
    agent_id: str,
    to: Annotated[Literal["suspended", "published"], Form()],
) -> Response:
    pool = pool_of(request)
    agent = await load_agent(pool, user, agent_id)
    if to == "suspended":
        require(agent["status"] == "published", "Only a live agent can be suspended.")
        require(access.can_suspend_agent(user, agent), "Not allowed to suspend this agent.")
    else:
        require(agent["status"] == "suspended", "Only a suspended agent can be resumed.")
        require(access.can_resume_agent(user, agent), "Not allowed to resume this agent.")
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("UPDATE agents SET status = %s WHERE id = %s", (to, agent_id))
        await audit.append(
            conn,
            "agent.suspended" if to == "suspended" else "agent.resumed",
            principal=user.username,
            agent_id=agent_id,
            detail={},
        )
    notice = (
        f"{agent_id} is suspended: it stops listening, and every action is refused."
        if to == "suspended"
        else f"{agent_id} is live again."
    )
    return back(request, f"/agents/{agent_id}", notice)


# --- Checks and the sandbox -----------------------------------------------------------------------


@router.post("/agents/{agent_id}/versions/{version}/checks")
async def run_checks(request: Request, user: Actor, agent_id: str, version: int) -> Response:
    """Run a version's checks, as the person who starts them. Nothing is changed by a check."""
    pool = pool_of(request)
    agent = await load_agent(pool, user, agent_id)
    require(access.can_edit_agent(user, agent), "Only the agent's team can run its checks.")
    found = await one(
        pool,
        "SELECT manifest FROM agent_versions WHERE agent_id = %s AND version = %s",
        agent_id,
        version,
    )
    manifest = found["manifest"]
    # One set at a time: each check costs model calls, and a second click adds nothing.
    if not (await checks.report(pool, agent_id, version, manifest)).running:
        count = await checks.start(
            pool, agent_id=agent_id, version=version, manifest=manifest, user=user.username
        )
        async with pool.connection() as conn, conn.transaction():
            await audit.append(
                conn,
                "checks.started",
                principal=user.username,
                agent_id=agent_id,
                detail={"version": version, "checks": count},
            )
    return templates.TemplateResponse(
        request,
        "_checks.html",
        {
            "agent": agent,
            "report": await checks.report(pool, agent_id, version, manifest),
            "can_run": True,
        },
    )


@router.post("/agents/{agent_id}/sandbox")
async def sandbox(
    request: Request,
    user: Actor,
    agent_id: str,
    question: Annotated[str, Form()],
    version: Annotated[int, Form()],
) -> Response:
    """Try a version before it is live. The run acts as the tester, with the agent's grants."""
    pool = pool_of(request)
    agent = await load_agent(pool, user, agent_id)
    require(access.can_edit_agent(user, agent), "Only the agent's team can try a draft.")
    await one(
        pool,
        "SELECT 1 AS ok FROM agent_versions WHERE agent_id = %s AND version = %s",
        agent_id,
        version,
    )
    with telemetry.tracer.start_as_current_span(
        "console.sandbox",
        attributes={"gen_ai.agent.name": agent_id, "coworkers.surface": "console"},
    ) as span:
        run_id = await queue.enqueue(
            pool,
            agent_id=agent_id,
            agent_version=version,
            event_key=f"console:{uuid4()}",
            principal=user.username,
            venue={"surface": "console", "sandbox": True, "restricted": False},
            input={"text": question.strip()[:4000]},
            trace_context=telemetry.carrier(),
        )
        span.set_attribute("coworkers.run.id", str(run_id))
    row = await one(pool, "SELECT * FROM runs WHERE id = %s", run_id)
    return templates.TemplateResponse(
        request, "_sandbox_run.html", {"run": row, "answers": [], "events": []}
    )
