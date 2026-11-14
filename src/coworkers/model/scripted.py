"""A deterministic model for tests, CI gates and load benchmarks. No network, no key."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Sequence

from coworkers.model.base import Message, ToolCall, ToolSpec, Turn

Script = Callable[[Sequence[Message], Sequence[ToolSpec]], Turn]


class ScriptedModel:
    """Replays a fixed list of turns, or computes each turn from the conversation."""

    name = "scripted"

    def __init__(self, script: Sequence[Turn] | Script, *, delay_seconds: float = 0.0) -> None:
        self._script = script
        self._delay = delay_seconds  # stands in for a provider's latency in load tests
        self._index = 0
        self.seen: list[Sequence[Message]] = []

    async def turn(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Turn:
        self.seen.append(tuple(messages))
        if self._delay:
            await asyncio.sleep(self._delay)
        if callable(self._script):
            return self._script(messages, tools)
        if self._index >= len(self._script):
            raise AssertionError("scripted model ran out of turns")
        turn = self._script[self._index]
        self._index += 1
        return turn


_OWNER = re.compile(r"who owns ([a-z0-9-]+)", re.I)
_TICKET = re.compile(r"open .*ticket.* for (.+?)[.?!]?$", re.I | re.S)
# A ticket skill started from an emoji: the instruction, then the message it is about.
_TICKET_ABOUT = re.compile(r"open a ticket.*\nThe message this is about[^\n]*\n(.+)$", re.I | re.S)


def rule_based(messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Turn:
    """A stand-in model that follows three fixed rules. No network, no key, same every time.

    It exists so the whole pipeline (chat, queue, policy, tokens, connectors, approvals) can
    be exercised end to end in CI and under load without paying for or depending on a
    provider. It is not an attempt at intelligence.
    """
    last = messages[-1]
    if last.role == "tool":
        return Turn(text=f"Done. The system answered:\n{last.content[:600]}")
    question = last.content.rsplit("\n", 1)[-1]
    call_id = f"call_{len(messages)}"
    if match := _TICKET_ABOUT.search(last.content):
        about = match.group(1).strip()
        arguments = {"project": "eng", "subject": about[:120], "description": about[:500]}
        return Turn(tool_calls=(ToolCall(call_id, "tickets.create", arguments),))
    if match := _TICKET.search(question):
        subject = match.group(1).strip()[:120]
        arguments = {"project": "eng", "subject": subject, "description": question[:500]}
        return Turn(tool_calls=(ToolCall(call_id, "tickets.create", arguments),))
    if match := _OWNER.search(question):
        return Turn(tool_calls=(ToolCall(call_id, "code.owners", {"service": match.group(1)}),))
    return Turn(text="I am the rule-based stand-in model and have no rule for that.")
