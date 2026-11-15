"""Console actions: everything that changes state.

Each handler takes ``acting_user`` (a session plus its CSRF token), loads the records, checks
the rule in ``access`` again, makes the change and writes an audit event in one transaction,
then redirects back with a one-line notice.
"""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import yaml
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import Text, case, exists, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from coworkers import approvals, checks, telemetry
from coworkers.config import get_settings
from coworkers.console import access
from coworkers.console.access import User
from coworkers.console.auth import Actor, Forbidden, Viewer
from coworkers.console.views import fetch, load_agent, one, page, pool_of, templates
from coworkers.policy import team
from coworkers.skills import as_lines, parse_lines, slug
from coworkers.store import audit, queue
from coworkers.store import tables as t
from coworkers.store.db import fetch_one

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
    await one(pool, select(t.sources.c.id).where(t.sources.c.id == source_id))
    g = t.grants
    open_already = exists().where(
        g.c.agent_id == agent_id,
        g.c.source_id == source_id,
        g.c.action.is_(None),
        g.c.revoked_at.is_(None),
        or_(g.c.expires_at.is_(None), g.c.expires_at > func.now()),
    )
    asked = select(
        *(literal(v, Text) for v in (agent_id, source_id, user.username, note.strip()[:500]))
    ).where(~open_already)
    request_it = (
        g.insert()
        .from_select(["agent_id", "source_id", "requested_by", "note"], asked)
        .returning(g.c.id)
    )
    async with pool.begin() as conn:
        row = await fetch_one(conn, request_it)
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
    grant = await one(pool, select(t.grants).where(t.grants.c.id == grant_id))
    source = await one(pool, select(t.sources).where(t.sources.c.id == grant["source_id"]))
    agent = await one(pool, select(t.agents).where(t.agents.c.id == grant["agent_id"]))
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
    g = t.grants
    undecided = update(g).where(g.c.id == grant_id, g.c.approved_by.is_(None))
    async with pool.begin() as conn:
        if choice == "approve":
            # Access always expires; renewing it is a decision someone makes again.
            await conn.execute(
                undecided.where(g.c.revoked_at.is_(None)).values(
                    approved_by=user.username,
                    decided_at=func.now(),
                    expires_at=func.now() + timedelta(days=days),
                )
            )
        else:
            await conn.execute(undecided.values(revoked_at=func.now(), decided_at=func.now()))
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
    g = t.grants
    async with pool.begin() as conn:
        await conn.execute(
            update(g)
            .where(g.c.id == grant_id, g.c.revoked_at.is_(None))
            .values(revoked_at=func.now())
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


def _latest_version(agent_id: str) -> Any:
    v = t.agent_versions
    return select(v).where(v.c.agent_id == agent_id).order_by(v.c.version.desc()).limit(1)


def _version(agent_id: str, version: int) -> Any:
    v = t.agent_versions
    return select(v.c.manifest).where(v.c.agent_id == agent_id, v.c.version == version)


# --- Agents: create, change, approve, suspend -----------------------------------------------------


def _lines(value: str) -> list[str]:
    return [
        item for item in (part.strip().lstrip("#") for part in re.split(r"[,\s]+", value)) if item
    ]


@router.get("/agents/new/start")
async def new_agent(request: Request, user: Viewer) -> Response:
    s = t.sources
    sources = await fetch(
        pool_of(request), select(s.c.id, s.c.owner, s.c.manifest).order_by(s.c.id)
    )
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
    claim_name = (
        insert(t.agents)
        .values(id=agent_id, home_channel=team, sponsor=user.username)
        .on_conflict_do_nothing(index_elements=[t.agents.c.id])
        .returning(t.agents.c.id)
    )
    async with pool.begin() as conn:
        if await conn.scalar(claim_name) is None:
            request.session["flash"] = f"The name {agent_id} is taken."
            return RedirectResponse("/agents/new/start", status_code=303)
        await conn.execute(
            t.agent_versions.insert().values(
                agent_id=agent_id, version=1, manifest=manifest, created_by=user.username
            )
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
    latest = await one(pool, _latest_version(agent_id))
    g, src = t.grants, t.sources
    asked_or_held = exists().where(
        g.c.source_id == src.c.id,
        g.c.agent_id == agent_id,
        g.c.action.is_(None),
        g.c.revoked_at.is_(None),
        or_(g.c.expires_at.is_(None), g.c.expires_at > func.now()),
    )
    sources = await fetch(
        pool, select(src.c.id, src.c.manifest).where(asked_or_held).order_by(src.c.id)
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
    async with pool.begin() as conn:
        latest = await fetch_one(conn, _latest_version(agent_id).with_for_update())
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
            t.agent_versions.insert().values(
                agent_id=agent_id, version=version, manifest=manifest, created_by=user.username
            )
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
    async with pool.begin() as conn:
        latest = await fetch_one(conn, _latest_version(agent_id).with_for_update())
        assert latest is not None
        if latest["version"] != version:
            return back(request, f"/agents/{agent_id}", "A newer version exists; review that one.")
        require(
            access.can_approve_version(user, agent, latest),
            "A version is approved by a second member of the agent's team, not its author.",
        )
        report = await checks.report(pool, agent_id, version, latest["manifest"])
        require(report.passed, "A version is published only when its checks have passed.")
        v, a = t.agent_versions, t.agents
        await conn.execute(
            update(v)
            .where(v.c.agent_id == agent_id, v.c.version == version)
            .values(approved_by=user.username, approved_at=func.now())
        )
        # Approval publishes. A suspended agent stays suspended until someone resumes it.
        await conn.execute(
            update(a)
            .where(a.c.id == agent_id)
            .values(
                published_version=version,
                status=case((a.c.status == "draft", "published"), else_=a.c.status),
            )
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
    async with pool.begin() as conn:
        await conn.execute(update(t.agents).where(t.agents.c.id == agent_id).values(status=to))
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
    found = await one(pool, _version(agent_id, version))
    manifest = found["manifest"]
    # One set at a time: each check costs model calls, and a second click adds nothing.
    if not (await checks.report(pool, agent_id, version, manifest)).running:
        count = await checks.start(
            pool, agent_id=agent_id, version=version, manifest=manifest, user=user.username
        )
        async with pool.begin() as conn:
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
    await one(pool, _version(agent_id, version))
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
    row = await one(pool, select(t.runs).where(t.runs.c.id == run_id))
    return templates.TemplateResponse(
        request, "_sandbox_run.html", {"run": row, "answers": [], "events": []}
    )
