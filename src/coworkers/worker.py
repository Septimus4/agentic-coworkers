"""Worker: ``python -m coworkers.worker``. Claims runs and executes the agent loop.

A worker holds no credential for chat or for any source system. It reads and writes the
platform database, calls the model, and asks the token service for a token per action.
Run as many as the queue needs; they coordinate only through the database.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import signal
import socket
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from coworkers import mesh, telemetry
from coworkers.agent.gateway import ActionGateway, Pending
from coworkers.agent.loop import run_loop
from coworkers.agent.prompt import system_prompt
from coworkers.config import Settings, get_settings
from coworkers.model import ChatCompletionsModel, Message, Model, ScriptedModel, ToolSpec
from coworkers.model.base import from_wire, to_wire
from coworkers.model.embed import Embedder, OpenAIEmbedder
from coworkers.model.scripted import rule_based
from coworkers.policy import team
from coworkers.store import queue
from coworkers.store.db import Pool, apply_schema, open_pool
from coworkers.sts.http import HttpTokenClient

log = logging.getLogger("coworkers.worker")
WORKER = f"{socket.gethostname()}-{os.getpid()}"

EXHAUSTED = "I ran out of steps before finishing. Try a narrower question."
FAILED = "Something went wrong on my side and I could not finish. The team has the details."


async def tools_for(
    pool: Pool, run: DictRow, manifest: Mapping[str, Any], embedder: Embedder | None = None
) -> list[ToolSpec]:
    """Tools of every source the agent holds a live grant for, plus the other agents, minus
    what its team turned off (policy would refuse those anyway; the model need not see them)."""
    agent_id = run["agent_id"]
    off = {action for action, choice in team.choices(manifest).items() if choice == "off"}
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT s.id, s.manifest FROM sources s WHERE EXISTS (SELECT 1 FROM grants g WHERE "
            "g.source_id = s.id AND g.agent_id = %s AND g.action IS NULL AND g.approved_by IS NOT "
            "NULL AND g.revoked_at IS NULL AND (g.expires_at IS NULL OR g.expires_at > now()))",
            (agent_id,),
        )
        sources = await cur.fetchall()
    # Not the whole directory: the agents that fit this question best.
    question = str(run["input"].get("text", ""))
    others, total = await mesh.directory(pool, run, question, embedder=embedder)
    tools = [
        ToolSpec(f"{s['id']}.{t['name']}", t["description"], t["parameters"])
        for s in sources
        for t in s["manifest"].get("tools", [])
        if f"{s['id']}.{t['name']}" not in off
    ]
    if others and len(run["actor_chain"]) < mesh.MAX_DEPTH and mesh.ASK not in off:
        tools.append(ask_agent_tool(others, total))
        if total > len(others) and mesh.FIND not in off:
            tools.append(FIND_AGENT_TOOL)
    return tools


def ask_agent_tool(others: list[DictRow], total: int) -> ToolSpec:
    """Who else there is to ask, and what each is for: all of them while they are few,
    otherwise the ones that fit the question best."""
    directory = "\n".join(
        f"- {a['id']} ({a['home_channel']}): {a['description'] or ''}" for a in others
    )
    whole = total == len(others)
    listed = (
        "Agents:"
        if whole
        else f"There are {total} agents. These fit the question best; if none is right, "
        f"search the others with {mesh.FIND}:"
    )
    agent: dict[str, Any] = {"type": "string", "description": "The agent's id."}
    if whole:
        agent["enum"] = [a["id"] for a in others]
    return ToolSpec(
        mesh.ASK,
        "Consult another team's agent when the question belongs to that team. It answers for "
        "the same person, from its own team's sources and rules. It only answers: it does not "
        "create or change anything. It may reply with a question instead: if you know the "
        "answer, consult it again with the full question and that fact; if you do not, put "
        f"its question to the person. {listed}\n{directory}",
        {
            "type": "object",
            "properties": {
                "agent": agent,
                "question": {
                    "type": "string",
                    "description": "The full question, with the context the other agent needs.",
                },
            },
            "required": ["agent", "question"],
        },
    )


FIND_AGENT_TOOL = ToolSpec(
    mesh.FIND,
    "Search the directory of teams' agents by what they are for. Returns the few that match "
    f"best, to consult with {mesh.ASK}.",
    {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "A few words for the subject, e.g. 'payroll', 'vpn access'.",
            }
        },
        "required": ["query"],
    },
)


def first_messages(manifest: dict[str, Any], run: DictRow) -> list[Message]:
    thread = run["input"].get("thread") or []
    context = "".join(f"{m['by']}: {m['text']}\n" for m in thread)
    name = run["venue"].get("channel_name")
    where = f"#{name}" if name else "a private conversation"
    if asked_by := run["input"].get("asked_by"):
        # Consulted by another agent, for the same person. It may ask one thing back, which
        # ends this run (see ``mesh.complete``).
        user = (
            f"The agent {asked_by} consults you on behalf of {run['principal']}. Answer from "
            "your sources. If you cannot answer without one fact that only they would know, "
            f"reply with a single line that starts with {mesh.QUESTION} and asks for it. "
            f"Otherwise ask nothing back.\n{run['input'].get('text', '')}"
        )
        return [Message("system", system_prompt(manifest, run["principal"])), Message("user", user)]
    user = (
        f"Earlier in this thread ({where}):\n{context}\n" if context else ""
    ) + f"{run['principal']} asks in {where}:\n{run['input'].get('text', '')}"
    return [Message("system", system_prompt(manifest, run["principal"])), Message("user", user)]


ModelFor = Callable[[str], Model]
"""The model behind an alias (``default``, or one from ``MODEL_ALIASES``)."""


def step_limit(settings: Settings, manifest: Mapping[str, Any]) -> int:
    """A team may give its agent fewer steps than the platform allows, never more."""
    try:
        wanted = int(manifest.get("limits", {}).get("max_steps", settings.run_max_steps))
    except (AttributeError, TypeError, ValueError):
        return settings.run_max_steps
    return max(1, min(wanted, settings.run_max_steps))


async def handle(
    pool: Pool, settings: Settings, model_for: ModelFor, gateway: ActionGateway, run: DictRow
) -> str:
    """Run the loop for one claimed run. Returns how it ended: done, suspended or exhausted."""
    run_id = run["id"]
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT manifest FROM agent_versions WHERE agent_id = %s AND version = %s",
            (run["agent_id"], run["agent_version"]),
        )
        row = await cur.fetchone()
    assert row is not None

    async def save(history: Sequence[Message]) -> None:
        await queue.save_steps(pool, run_id, [to_wire(m) for m in history])

    manifest = row["manifest"]
    saved = await queue.load_steps(pool, run_id)
    messages = [from_wire(m) for m in saved] or first_messages(manifest, run)

    result = await run_loop(
        model_for(str(manifest.get("model") or "default")),
        gateway,
        run_id,
        messages,
        await tools_for(pool, run, manifest, gateway.embedder),
        max_steps=step_limit(settings, manifest),
        context_tokens=settings.run_context_tokens,
        checkpoint=save,
    )
    await save(result.messages)
    usage = {
        "input_tokens": result.usage.input_tokens,
        "output_tokens": result.usage.output_tokens,
        "context_peak": result.context_peak,
        "results_cleared": result.cleared,
    }

    if result.status == "suspended":
        approvals = [p for p in result.pending if isinstance(p, Pending)]
        for pending in approvals:
            await _request_approval(pool, run_id, pending)
        # Waiting for a person takes precedence; consulted agents write their answers anyway.
        await queue.suspend(pool, run_id, worker=WORKER, on_agent=not approvals)
        return result.status
    answer = result.answer if result.status == "done" else EXHAUSTED
    if run["venue"].get("parent_run"):
        # Consulted by another agent: the answer goes to that run, not to chat.
        await mesh.complete(pool, run, answer, ok=True, usage=usage, worker=WORKER)
    else:
        await queue.finish(pool, run_id, worker=WORKER, usage=usage, reply=answer)
    return result.status


async def _request_approval(pool: Pool, run_id: Any, pending: Pending) -> None:
    """Queue the approval card once, even if the run is resumed and parked again."""
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "UPDATE approvals SET posted_at = now() WHERE id = %s AND posted_at IS NULL "
            "RETURNING id",
            (pending.approval_id,),
        )
        if await cur.fetchone() is None:
            return
        payload = {
            "approval_id": pending.approval_id,
            "approver": pending.approver,
            "action": pending.call.name,
            "arguments": dict(pending.call.arguments),
        }
        await conn.execute(
            "INSERT INTO outbox (run_id, kind, payload) VALUES (%s, 'approval', %s)",
            (run_id, Jsonb(payload)),
        )


def models(settings: Settings) -> ModelFor:
    """One client per model in use. An alias the platform does not know gets the default."""

    @functools.cache
    def named(name: str) -> Model:
        if name == "scripted":  # the rule-based stand-in, for CI and load runs
            return ScriptedModel(rule_based, delay_seconds=settings.scripted_delay_ms / 1000)
        return ChatCompletionsModel(
            model=name,
            base_url=settings.openai_base_url,
            api_key=settings.secret("openai_api_key"),
        )

    return lambda alias: named(settings.model_aliases.get(alias, settings.model_default))


def embedder(settings: Settings) -> Embedder | None:
    """The model that finds agents by meaning. None with the stand-in model, or when no
    embedding model is set: the directory is then matched by words only."""
    if settings.model_default == "scripted" or not settings.embedding_model:
        return None
    return OpenAIEmbedder(
        model=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
        base_url=settings.openai_base_url,
        api_key=settings.secret("openai_api_key"),
    )


async def _keep_lease(pool: Pool, run_id: Any, lease: int) -> None:
    while await queue.heartbeat(pool, run_id, worker=WORKER, lease_seconds=lease):
        await asyncio.sleep(lease / 3)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    telemetry.setup("worker")
    settings = get_settings()
    model_for = models(settings)
    model_for("default")  # a missing model key is a startup error, not the first run's
    pool = await open_pool(settings.secret("database_url"))
    await apply_schema(pool)
    gateway = ActionGateway(
        pool,
        HttpTokenClient(settings.api_url, settings.secret("service_secret")),
        embedder=embedder(settings),
    )
    log.info(
        "worker %s up, model %s, %d runs at a time",
        WORKER,
        settings.model_default,
        settings.worker_concurrency,
    )
    # On SIGTERM, stop taking runs and finish the ones in hand. A run cut short anyway is
    # picked up by another worker when its lease runs out.
    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    # Runs spend their time waiting on the model and on source systems, so one process
    # works on several at once.
    await asyncio.gather(
        *(
            _work(pool, settings, model_for, gateway, stop)
            for _ in range(settings.worker_concurrency)
        )
    )
    await pool.close()


async def _work(
    pool: Pool,
    settings: Settings,
    model_for: ModelFor,
    gateway: ActionGateway,
    stop: asyncio.Event,
) -> None:
    while not stop.is_set():
        run = await queue.claim(
            pool,
            worker=WORKER,
            lease_seconds=settings.run_lease_seconds,
            per_agent=settings.agent_max_running,
        )
        if run is None:
            await asyncio.sleep(0.5)
            continue
        log.info("run %s for %s by %s", run["id"], run["agent_id"], run["principal"])
        lease = asyncio.create_task(_keep_lease(pool, run["id"], settings.run_lease_seconds))
        try:
            await _traced(pool, settings, model_for, gateway, run)
        finally:
            lease.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await lease


async def _traced(
    pool: Pool, settings: Settings, model_for: ModelFor, gateway: ActionGateway, run: DictRow
) -> None:
    """One span per attempt, inside the trace that the surface started for this request."""
    agent, started = run["agent_id"], time.monotonic()
    if run["attempts"] == 1 and not run["usage"]:
        waited = (datetime.now(UTC) - run["created_at"]).total_seconds()
        telemetry.queue_wait.record(waited, {"agent": agent})
    with telemetry.tracer.start_as_current_span(
        f"invoke_agent {agent}",
        context=telemetry.context_from(run["trace_context"]),
        attributes={
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": agent,
            "coworkers.run.id": str(run["id"]),
            "coworkers.agent.version": run["agent_version"],
            "coworkers.attempt": run["attempts"],
        },
    ) as span:
        try:
            if run["attempts"] > queue.MAX_ATTEMPTS:
                raise RuntimeError("too many attempts")  # noqa: TRY301 - same ending as any failure
            outcome = await handle(pool, settings, model_for, gateway, run)
        except Exception as exc:
            log.exception("run %s failed", run["id"])
            outcome = "failed"
            span.set_status(telemetry.trace.StatusCode.ERROR, type(exc).__name__)
            if run["venue"].get("parent_run"):
                await mesh.complete(pool, run, FAILED, ok=False, usage={}, worker=WORKER)
            else:
                await queue.finish(
                    pool, run["id"], worker=WORKER, usage={}, error=repr(exc)[:500], reply=FAILED
                )
        span.set_attribute("coworkers.outcome", outcome)
    telemetry.runs.add(1, {"agent": agent, "outcome": outcome})
    telemetry.run_duration.record(time.monotonic() - started, {"agent": agent, "outcome": outcome})


if __name__ == "__main__":
    asyncio.run(main())
