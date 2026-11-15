"""The only way an agent touches a system: decision, token, call, record.

The worker that runs this holds no credential for any source. It asks the token service
for a token per call; without one there is nothing to call with.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from coworkers import mesh
from coworkers.mesh import Delegated, Found
from coworkers.model import ToolCall
from coworkers.model.embed import Embedder
from coworkers.store import audit
from coworkers.store.db import Pool, fetch_one
from coworkers.store.tables import actions
from coworkers.sts import Denied, Granted, NeedsApproval, TokenClient, args_hash
from coworkers.telemetry import tracer

MAX_RESULT_CHARS = 12_000
log = logging.getLogger("coworkers.gateway")

Caller = Callable[[str, str, str, Mapping[str, Any]], Awaitable[tuple[str, bool]]]
"""(url, token, tool, arguments) -> (text, is_error)"""


@dataclass(frozen=True)
class Result:
    text: str
    is_error: bool = False
    restricted: bool = False
    """Not every employee may see this, so the answer must not be posted to a room."""


_OPEN = re.compile(r'"audience"\s*:\s*"everyone"')
_RESTRICTED = re.compile(r'"audience"\s*:\s*"restricted"')


def is_restricted(text: str, is_error: bool) -> bool:
    """Whether a result holds something not every employee may see. Fails closed.

    Connectors mark each item ``everyone`` or ``restricted``. A result with content but no
    mark, or with a mark lost to truncation, counts as restricted. Our own error messages and
    empty results hold nothing from a source.
    """
    if is_error or not text.strip():
        return False
    return bool(_RESTRICTED.search(text)) or not _OPEN.search(text)


@dataclass(frozen=True)
class Pending:
    """A human has to decide. The run is parked; nothing was executed."""

    approval_id: str
    approver: str
    call: ToolCall


@dataclass(frozen=True)
class Waiting:
    """Another agent was consulted. The run is parked until it answers."""

    agent: str
    call: ToolCall


@dataclass(frozen=True)
class Refused:
    reason: str


Outcome = Result | Pending | Waiting | Refused


async def mcp_call(
    url: str, token: str, tool: str, arguments: Mapping[str, Any]
) -> tuple[str, bool]:
    async with (
        httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30) as http,
        Client(streamable_http_client(url, http_client=http)) as client,
    ):
        result = await client.call_tool(tool, dict(arguments))
    text = "\n".join(c.text for c in result.content if isinstance(c, TextContent))
    return text[:MAX_RESULT_CHARS], bool(result.is_error)


class ActionGateway:
    def __init__(
        self,
        pool: Pool,
        tokens: TokenClient,
        caller: Caller = mcp_call,
        embedder: Embedder | None = None,
    ) -> None:
        self._pool = pool
        self._tokens = tokens
        self._call = caller
        self.embedder = embedder  # for finding agents by meaning; None: by words only

    async def execute(self, run_id: UUID, call: ToolCall) -> Outcome:
        with tracer.start_as_current_span(f"execute_tool {call.name}") as span:
            outcome = await self._execute(run_id, call)
            span.set_attributes(
                {
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.tool.name": call.name,
                    "gen_ai.tool.call.id": call.id,
                    "coworkers.outcome": type(outcome).__name__.lower(),
                    "coworkers.is_error": isinstance(outcome, Result) and outcome.is_error,
                }
            )
            return outcome

    async def _execute(self, run_id: UUID, call: ToolCall) -> Outcome:
        if "_invalid_json" in call.arguments:
            return Result("The arguments were not valid JSON. Send them again.", is_error=True)

        # Idempotency: a retried run must not repeat an action it already performed.
        recorded = await self._recorded(run_id, call.id)
        if recorded is not None:
            return recorded

        grant = await self._tokens.request(run_id, call.id, call.name, call.arguments)
        if isinstance(grant, Denied):
            return Refused(grant.reason)
        if isinstance(grant, NeedsApproval):
            return Pending(grant.approval_id, grant.approver, call)
        if isinstance(grant, Delegated):
            return Waiting(grant.agent, call)
        if isinstance(grant, Found):  # the platform's own directory: no connector, no token
            query = str(call.arguments.get("query", ""))
            text = await mesh.search(self._pool, run_id, query, self.embedder)
            return await self._record(run_id, call, grant.decision_id, text, False)
        return await self._perform(run_id, call, grant)

    async def _recorded(self, run_id: UUID, call_id: str) -> Result | None:
        stmt = select(actions.c.result).where(
            actions.c.run_id == run_id, actions.c.call_id == call_id
        )
        async with self._pool.begin() as conn:
            row = await fetch_one(conn, stmt)
        if row is None:
            return None
        if row["result"] is None:
            # Started but never finished: the worker died mid-call. We do not know whether a
            # write landed, so we say so instead of doing it twice.
            return Result(
                "This action was started earlier and its outcome is unknown. It was not "
                "repeated. Check the target system before trying again.",
                is_error=True,
            )
        stored = row["result"]
        return Result(stored["text"], stored["is_error"], stored.get("restricted", True))

    async def _perform(self, run_id: UUID, call: ToolCall, grant: Granted) -> Result:
        if not grant.read_only:
            # Writes are recorded before they happen; reads are safe to repeat.
            async with self._pool.begin() as conn:
                await conn.execute(
                    actions.insert().values(
                        run_id=run_id,
                        call_id=call.id,
                        action=call.name,
                        decision_id=UUID(grant.decision_id),
                    )
                )
        try:
            text, is_error = await self._call(
                grant.url, grant.token, call.name.split(".", 1)[1], call.arguments
            )
        except Exception:  # noqa: BLE001 - any transport failure becomes a tool error
            # The reason stays in our logs and trace: it can name internal hosts. For a write,
            # the request may have landed before the connection failed.
            log.exception("%s failed for run %s", call.name, run_id)
            system = call.name.split(".")[0]
            text, is_error = f"The {system} system could not be reached.", True
            if not grant.read_only:
                text += (
                    " The change may or may not have been made. Do not repeat it; tell the "
                    "user to check there first."
                )
        return await self._record(run_id, call, grant.decision_id, text, is_error)

    async def _record(
        self, run_id: UUID, call: ToolCall, decision_id: str, text: str, is_error: bool
    ) -> Result:
        """Keep the result in the run's ledger, with who may see it, and note it in the log."""
        restricted = is_restricted(text, is_error)
        result = {"text": text, "is_error": is_error, "restricted": restricted}
        ledger = insert(actions).values(
            run_id=run_id,
            call_id=call.id,
            action=call.name,
            decision_id=UUID(decision_id),
            result=result,
        )
        ledger = ledger.on_conflict_do_update(
            index_elements=[actions.c.run_id, actions.c.call_id],
            set_={"result": ledger.excluded.result},
        )
        async with self._pool.begin() as conn:
            await conn.execute(ledger)
            await audit.append(
                conn,
                "action.executed",
                run_id=run_id,
                detail={
                    "decision_id": decision_id,
                    "action": call.name,
                    "args_sha256": args_hash(call.arguments),
                    "is_error": is_error,
                    "restricted": restricted,
                },
            )
        return Result(text, is_error, restricted)
