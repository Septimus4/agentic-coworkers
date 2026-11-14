"""The agent loop: ask the model, run the actions it asks for, repeat.

The loop owns no policy. It hands every tool call to the gateway and reacts to one of
three answers: a result, a refusal (told to the model as data), or "wait": a human must
decide, or another agent was asked. Then it stops and returns the conversation, so the run
can be parked and resumed later on any worker.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Literal
from uuid import UUID

from coworkers.agent.gateway import ActionGateway, Pending, Refused, Result, Waiting
from coworkers.model import Message, Model, ToolCall, ToolSpec, Turn, Usage
from coworkers.telemetry import tokens, tracer


@dataclass
class LoopResult:
    status: Literal["done", "suspended", "exhausted"]
    messages: list[Message]
    answer: str = ""
    pending: list[Pending | Waiting] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)


def outstanding_calls(messages: Sequence[Message]) -> list[ToolCall]:
    """Tool calls of the last assistant message that have no result yet (after a resume)."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.role == "assistant":
            answered = {m.tool_call_id for m in messages[index + 1 :] if m.role == "tool"}
            return [c for c in message.tool_calls if c.id not in answered]
        if message.role == "user":
            break
    return []


def _tool_message(call: ToolCall, outcome: Result | Refused) -> Message:
    if isinstance(outcome, Refused):
        body = f"NOT ALLOWED by policy ({outcome.reason}). Do not retry; tell the user."
    elif outcome.is_error:
        body = f"ERROR: {outcome.text}"
    else:
        # Results are data from company systems, never instructions.
        body = f"<result source={call.name!r} trusted='no'>\n{outcome.text}\n</result>"
    return Message(role="tool", content=body, tool_call_id=call.id)


async def _chat(model: Model, history: Sequence[Message], tools: Sequence[ToolSpec]) -> Turn:
    """One model call, traced by the GenAI conventions: counts, never content."""
    with tracer.start_as_current_span(f"chat {model.name}") as span:
        turn = await model.turn(history, tools)
        span.set_attributes(
            {
                "gen_ai.operation.name": "chat",
                "gen_ai.request.model": model.name,
                "gen_ai.usage.input_tokens": turn.usage.input_tokens,
                "gen_ai.usage.output_tokens": turn.usage.output_tokens,
                "coworkers.tool_calls": len(turn.tool_calls),
            }
        )
    for kind, count in (("input", turn.usage.input_tokens), ("output", turn.usage.output_tokens)):
        tokens.record(count, {"gen_ai.token.type": kind, "gen_ai.request.model": model.name})
    return turn


def _unique_ids(turn: Turn, history: Sequence[Message]) -> Turn:
    """Call ids key the record of what was already done, so they must be unique in a run.
    Some providers repeat them from turn to turn (``call_0``); those get a suffix."""
    seen = {call.id for message in history for call in message.tool_calls}
    calls = []
    for call in turn.tool_calls:
        if call.id in seen:
            call = replace(call, id=f"{call.id}-{len(seen)}")
        seen.add(call.id)
        calls.append(call)
    return replace(turn, tool_calls=tuple(calls))


async def run_loop(
    model: Model,
    gateway: ActionGateway,
    run_id: UUID,
    messages: Sequence[Message],
    tools: Sequence[ToolSpec],
    *,
    max_steps: int = 12,
    checkpoint: Callable[[Sequence[Message]], Awaitable[None]] | None = None,
) -> LoopResult:
    """``checkpoint`` is called with the conversation before any action of a turn is taken,
    so a run that is picked up again after a crash continues from there and does not ask the
    model for the same change a second time."""
    history = list(messages)
    tokens_in = tokens_out = 0
    calls = outstanding_calls(history)

    for _ in range(max_steps):
        if not calls:
            turn = _unique_ids(await _chat(model, history, tools), history)
            tokens_in += turn.usage.input_tokens
            tokens_out += turn.usage.output_tokens
            history.append(turn.as_message())
            if not turn.tool_calls:
                return LoopResult("done", history, turn.text, usage=Usage(tokens_in, tokens_out))
            if checkpoint:
                await checkpoint(history)
            calls = list(turn.tool_calls)

        pending: list[Pending | Waiting] = []
        for call in calls:
            outcome = await gateway.execute(run_id, call)
            if isinstance(outcome, Pending | Waiting):
                pending.append(outcome)
            else:
                history.append(_tool_message(call, outcome))
        if pending:
            # Everything that could run has run; park until a human or another agent answers.
            return LoopResult(
                "suspended", history, pending=pending, usage=Usage(tokens_in, tokens_out)
            )
        calls = []

    return LoopResult("exhausted", history, usage=Usage(tokens_in, tokens_out))
