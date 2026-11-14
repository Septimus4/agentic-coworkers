"""The only way an agent touches a system: decision, token, call, record.

The worker that runs this holds no credential for any source. It asks the token service
for a token per call; without one there is nothing to call with.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from psycopg.types.json import Jsonb

from coworkers.model import ToolCall
from coworkers.store import audit
from coworkers.store.db import Pool
from coworkers.sts import Denied, Granted, NeedsApproval, TokenClient, args_hash
from coworkers.telemetry import tracer

MAX_RESULT_CHARS = 12_000

Caller = Callable[[str, str, str, Mapping[str, Any]], Awaitable[tuple[str, bool]]]
"""(url, token, tool, arguments) -> (text, is_error)"""


@dataclass(frozen=True)
class Result:
    text: str
    is_error: bool = False


@dataclass(frozen=True)
class Pending:
    """A human has to decide. The run is parked; nothing was executed."""

    approval_id: str
    approver: str
    call: ToolCall


@dataclass(frozen=True)
class Refused:
    reason: str


Outcome = Result | Pending | Refused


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
    def __init__(self, pool: Pool, tokens: TokenClient, caller: Caller = mcp_call) -> None:
        self._pool = pool
        self._tokens = tokens
        self._call = caller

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
        return await self._perform(run_id, call, grant)

    async def _recorded(self, run_id: UUID, call_id: str) -> Result | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT result FROM actions WHERE run_id = %s AND call_id = %s", (run_id, call_id)
            )
            row = await cur.fetchone()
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
        return Result(row["result"]["text"], row["result"]["is_error"])

    async def _perform(self, run_id: UUID, call: ToolCall, grant: Granted) -> Result:
        if not grant.read_only:
            # Writes are recorded before they happen; reads are safe to repeat.
            async with self._pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO actions (run_id, call_id, action, decision_id) "
                    "VALUES (%s, %s, %s, %s)",
                    (run_id, call.id, call.name, grant.decision_id),
                )
        try:
            text, is_error = await self._call(
                grant.url, grant.token, call.name.split(".", 1)[1], call.arguments
            )
        except Exception as exc:  # noqa: BLE001 - any transport failure becomes a tool error
            text, is_error = (
                f"The {call.name.split('.')[0]} system could not be reached: {exc}",
                True,
            )

        result = {"text": text, "is_error": is_error}
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO actions (run_id, call_id, action, decision_id, result) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (run_id, call_id) DO UPDATE SET result = EXCLUDED.result",
                (run_id, call.id, call.name, grant.decision_id, Jsonb(result)),
            )
            await audit.append(
                conn,
                "action.executed",
                run_id=run_id,
                detail={
                    "decision_id": grant.decision_id,
                    "action": call.name,
                    "args_sha256": args_hash(call.arguments),
                    "is_error": is_error,
                },
            )
        return Result(text, is_error)
