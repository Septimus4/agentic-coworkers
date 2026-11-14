"""The only model surface the rest of the platform imports.

Agents and the loop depend on :class:`Model`, never on a provider SDK. A provider is an
adapter that turns these normalized types into its own wire format and back.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

Role = Literal["system", "user", "assistant", "tool"]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: Mapping[str, Any]
    """JSON Schema of the arguments."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Mapping[str, Any]


@dataclass(frozen=True)
class Message:
    role: Role
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    """Set on ``tool`` messages: which call this result answers."""


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class Turn:
    """One model response: text for the user, tool calls to run, or both."""

    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Usage = field(default_factory=Usage)
    refused: bool = False

    def as_message(self) -> Message:
        return Message(role="assistant", content=self.text, tool_calls=self.tool_calls)


class Model(Protocol):
    name: str  # reported in traces and usage, e.g. "gpt-5.5" or "scripted"

    async def turn(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Turn: ...


def to_wire(message: Message) -> dict[str, Any]:
    """Plain JSON form, used to persist a conversation so a run can resume anywhere."""
    return {
        "role": message.role,
        "content": message.content,
        "tool_calls": [
            {"id": c.id, "name": c.name, "arguments": dict(c.arguments)} for c in message.tool_calls
        ],
        "tool_call_id": message.tool_call_id,
    }


def from_wire(data: Mapping[str, Any]) -> Message:
    return Message(
        role=data["role"],
        content=data.get("content", ""),
        tool_calls=tuple(
            ToolCall(c["id"], c["name"], c["arguments"]) for c in data.get("tool_calls", [])
        ),
        tool_call_id=data.get("tool_call_id"),
    )
