"""Skills: named things an agent does, started without writing a prompt.

A skill belongs to an agent version: a label, the instruction it stands for, and optionally
an emoji. People start one with a button under an answer, from the menu an agent shows when
it is mentioned without a question, or by reacting to a message with the emoji.

A skill is only a shorter way to ask. The run it starts acts as the person who pressed the
button, goes through the same policy and approvals, and is delivered by the same audience rule.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import and_, select

from coworkers import telemetry
from coworkers.approvals import Outcome
from coworkers.audience import restricted
from coworkers.store import queue
from coworkers.store.db import Pool, fetch_one
from coworkers.store.tables import agent_versions, agents, outbox, runs

MAX_SKILLS = 6


def _parent(run_id: UUID) -> Any:
    """The run a button hangs under, with its agent's live version and what it answered."""
    answer = (
        select(outbox.c.payload["text"].astext)
        .where(outbox.c.run_id == runs.c.id, outbox.c.kind == "reply")
        .order_by(outbox.c.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    return (
        select(
            runs.c.agent_id,
            runs.c.principal,
            runs.c.venue,
            runs.c.input,
            agents.c.status,
            agents.c.published_version,
            agent_versions.c.manifest,
            restricted(runs).label("restricted"),
            answer.label("answer"),
        )
        .join(agents, agents.c.id == runs.c.agent_id)
        .join(
            agent_versions,
            and_(
                agent_versions.c.agent_id == agents.c.id,
                agent_versions.c.version == agents.c.published_version,
            ),
        )
        .where(runs.c.id == run_id)
    )


@dataclass(frozen=True)
class Skill:
    id: str
    label: str
    prompt: str
    emoji: str | None = None


def slug(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:32] or "skill"


def skills_of(manifest: Mapping[str, Any]) -> list[Skill]:
    out = []
    for raw in manifest.get("skills") or []:
        label, prompt = str(raw.get("label", "")).strip(), str(raw.get("prompt", "")).strip()
        if label and prompt:
            emoji = str(raw.get("emoji") or "").strip(": ") or None
            out.append(Skill(str(raw.get("id") or slug(label)), label, prompt, emoji))
    return out[:MAX_SKILLS]


def parse_lines(text: str) -> list[dict[str, str]]:
    """The console's one-line form: ``label | emoji | what to do`` (the emoji is optional)."""
    skills = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split("|")]
        if len(parts) == 2:
            parts = [parts[0], "", parts[1]]
        if len(parts) == 3 and parts[0] and parts[2]:
            skill = {"id": slug(parts[0]), "label": parts[0][:40], "prompt": parts[2][:1000]}
            if parts[1]:
                skill["emoji"] = parts[1].strip(":")[:40]
            skills.append(skill)
    return skills[:MAX_SKILLS]


def as_lines(manifest: Mapping[str, Any]) -> str:
    return "\n".join(f"{s.label} | {s.emoji or ''} | {s.prompt}" for s in skills_of(manifest))


async def start_from_button(
    pool: Pool, *, parent_run_id: UUID, skill_id: str, user_name: str, user_id: str
) -> Outcome:
    """A click on a skill button: queue a run that continues the one the button hangs under."""
    async with pool.begin() as conn:
        parent = await fetch_one(conn, _parent(parent_run_id))
    if parent is None or parent["status"] != "published":
        return Outcome(False, "This agent is not available right now.")
    skill = next((s for s in skills_of(parent["manifest"]) if s.id == skill_id), None)
    if skill is None:
        return Outcome(False, "This agent no longer offers that.")
    if parent["restricted"] and user_name != parent["principal"]:
        # The earlier answer was for one person; only they can build on it.
        return Outcome(False, f"Only @{parent['principal']} can continue this.")

    thread = list(parent["input"].get("thread") or [])
    if parent["input"].get("text"):
        thread.append({"by": parent["principal"], "text": parent["input"]["text"]})
    if parent["answer"]:
        thread.append({"by": parent["agent_id"], "text": parent["answer"]})
    with telemetry.tracer.start_as_current_span(
        "mattermost.skill",
        attributes={"gen_ai.agent.name": parent["agent_id"], "coworkers.skill": skill.id},
    ) as span:
        run_id = await queue.enqueue(
            pool,
            agent_id=parent["agent_id"],
            agent_version=parent["published_version"],
            event_key=f"skill:{parent_run_id}:{skill.id}:{user_name}",
            principal=user_name,
            venue={**parent["venue"], "user_id": user_id},
            input={
                "text": skill.prompt,
                "thread": thread,
                "skill": skill.id,
                # What the earlier run read stays private in whatever this one says.
                "restricted_context": bool(parent["restricted"]),
            },
            trace_context=telemetry.carrier(),
        )
        if run_id is None:
            return Outcome(False, f"“{skill.label}” is already under way.")
        span.set_attribute("coworkers.run.id", str(run_id))
    return Outcome(True, f"On it: {skill.label}.")
