"""Context: what one model call may hold, and how a run stays under it.

A run's conversation grows with every result it reads. A model answers worse, slower and at
a higher price as it grows, long before its window is full. So every model call has a budget
(``RUN_CONTEXT_TOKENS``), a small fraction of any window, and the conversation is made to fit
it before each call.

Fitting clears the oldest results first. A cleared result loses its long text and keeps every
short field: ids, titles, links, dates, the audience mark. The agent can still cite what it
read and read it again. No model writes a summary: clearing is a pure function, costs no
call, and cannot turn text from a source into something that reads like an instruction.

Two limits. Sizes are estimates (characters, corrected by what the provider reported for the
previous call). And this module only shapes what the model sees: what a run read, and so who
may hear its answer, is kept in the action ledger and is not touched here.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from coworkers.model import Message, ToolSpec

CHARS_PER_TOKEN = 4
KEEP = 160  # characters of one field that survive clearing: enough for a title, a link, a date
LOW_WATER = 0.75  # clear down to this share of the budget, so clearing happens in batches

_RESULT = re.compile(
    r"\A<result source=(?P<source>'[^']*') trusted='no'>\n(?P<body>.*)\n</result>\Z", re.S
)


def result(source: str, body: str) -> str:
    """How a result is shown to the model: as data from a company system, never instructions."""
    return f"<result source={source!r} trusted='no'>\n{body}\n</result>"


def tokens(messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> int:
    """Roughly how many tokens a model call with these messages and tools takes."""
    chars = sum(
        len(m.content)
        + sum(len(c.name) + len(json.dumps(c.arguments, default=str)) for c in m.tool_calls)
        for m in messages
    )
    chars += sum(len(t.name) + len(t.description) + len(json.dumps(t.parameters)) for t in tools)
    return chars // CHARS_PER_TOKEN


def _short(value: Any) -> Any:
    if isinstance(value, str) and len(value) > KEEP:
        return f"{value[:KEEP]}… [{len(value) - KEEP} more characters cleared]"
    if isinstance(value, list):
        return [_short(v) for v in value]
    if isinstance(value, dict):
        return {k: _short(v) for k, v in value.items()}
    return value


def cleared(message: Message) -> Message | None:
    """The same result without its long text, or None when that would not make it smaller.

    Refusals, errors and results cleared before do not match and are left as they are. So
    is what another agent answered: that is already the short form of everything it read,
    and asking again would cost one of the few consultations a request may make.
    """
    match = _RESULT.match(message.content)
    if match is None or match["source"].startswith("'agents."):
        return None
    try:
        body = json.dumps(_short(json.loads(match["body"])), ensure_ascii=False)
    except ValueError:  # not JSON, or cut off: only its beginning is kept
        body = _short(match["body"])
    source = match["source"]
    text = (
        f"<result source={source} trusted='no' cleared='yes'>\n{body}\n</result>\n"
        f"[Long text was cleared to keep this conversation small. Call {source[1:-1]} again "
        "if you need it.]"
    )
    return replace(message, content=text) if len(text) < len(message.content) else None


def fit(
    messages: Sequence[Message], budget: int, *, fixed: int = 0, scale: float = 1.0
) -> tuple[list[Message], int]:
    """The conversation as it may be sent, and how many results were cleared to get there.

    ``fixed`` is what every call carries besides the messages (the tool definitions) and
    ``scale`` corrects the estimate. Results the model has already seen go first, oldest
    first; then, if it still does not fit, those it has not seen yet. The latest result is
    never cleared, so a call can exceed the budget only by one result.
    """
    history = list(messages)
    size = tokens(history) + fixed
    if size * scale <= budget:
        return history, 0
    results = [i for i, m in enumerate(history) if m.role == "tool"]
    count = 0
    for index in results[:-1]:
        smaller = cleared(history[index])
        if smaller is None:
            continue
        size -= (len(history[index].content) - len(smaller.content)) // CHARS_PER_TOKEN
        history[index] = smaller
        count += 1
        if size * scale <= budget * LOW_WATER:
            break
    return history, count
