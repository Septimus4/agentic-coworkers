"""Adapter for any endpoint that speaks the OpenAI chat completions format.

That covers OpenAI, Anthropic's compatibility endpoint, Mistral, vLLM, Ollama and most
gateways, so a provider is configuration: ``base_url``, ``api_key`` and ``model``.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from openai import AsyncOpenAI

from coworkers.model.base import Message, ToolCall, ToolSpec, Turn, Usage

# Function names on the wire allow only [a-zA-Z0-9_-]; our actions are "source.action".
_DOT = "__"


class ChatCompletionsModel:
    def __init__(
        self,
        *,
        model: str,
        base_url: str | None = None,
        api_key: str | None = None,
        max_retries: int = 3,
        timeout: float = 120.0,
        client: AsyncOpenAI | None = None,
    ) -> None:
        self._model = self.name = model
        # The SDK retries 408/409/429/5xx and connection errors with backoff.
        self._client = client or AsyncOpenAI(
            base_url=base_url, api_key=api_key, max_retries=max_retries, timeout=timeout
        )

    async def turn(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Turn:
        kwargs: dict[str, Any] = {"model": self._model, "messages": [_wire(m) for m in messages]}
        if tools:
            kwargs["tools"] = [_wire_tool(t) for t in tools]
        response = await self._client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        calls = tuple(
            ToolCall(
                id=c.id,
                name=c.function.name.replace(_DOT, "."),
                arguments=_parse_arguments(c.function.arguments),
            )
            for c in (choice.message.tool_calls or [])
            if c.type == "function"
        )
        usage = response.usage
        return Turn(
            text=choice.message.content or "",
            tool_calls=calls,
            usage=Usage(usage.prompt_tokens, usage.completion_tokens) if usage else Usage(),
            refused=bool(getattr(choice.message, "refusal", None))
            or choice.finish_reason == "content_filter",
        )


def _parse_arguments(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {"_invalid_json": raw}
    return parsed if isinstance(parsed, dict) else {"_invalid_json": raw}


def _wire(message: Message) -> dict[str, Any]:
    out: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        out["tool_calls"] = [
            {
                "id": c.id,
                "type": "function",
                "function": {
                    "name": c.name.replace(".", _DOT),
                    "arguments": json.dumps(c.arguments, sort_keys=True),
                },
            }
            for c in message.tool_calls
        ]
    if message.tool_call_id:
        out["tool_call_id"] = message.tool_call_id
    return out


def _wire_tool(tool: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name.replace(".", _DOT),
            "description": tool.description,
            "parameters": dict(tool.parameters),
        },
    }
