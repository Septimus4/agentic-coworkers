"""A deterministic model for tests, CI gates and load benchmarks. No network, no key."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from coworkers.model.base import Message, ToolSpec, Turn

Script = Callable[[Sequence[Message], Sequence[ToolSpec]], Turn]


class ScriptedModel:
    """Replays a fixed list of turns, or computes each turn from the conversation."""

    def __init__(self, script: Sequence[Turn] | Script) -> None:
        self._script = script
        self._index = 0
        self.seen: list[Sequence[Message]] = []

    async def turn(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Turn:
        self.seen.append(tuple(messages))
        if callable(self._script):
            return self._script(messages, tools)
        if self._index >= len(self._script):
            raise AssertionError("scripted model ran out of turns")
        turn = self._script[self._index]
        self._index += 1
        return turn
