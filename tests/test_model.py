"""The chat adapter's translation to and from the wire format, without a network."""

import json
from types import SimpleNamespace
from typing import Any

from coworkers.model import ChatCompletionsModel, Message, ScriptedModel, ToolCall, ToolSpec, Turn
from coworkers.model.scripted import rule_based

TOOL = ToolSpec(
    name="code.owners",
    description="Owning team of a service",
    parameters={"type": "object", "properties": {"service": {"type": "string"}}},
)


class FakeClient:
    """Stands in for AsyncOpenAI; records the request and returns a canned response."""

    def __init__(self, message: Any, finish_reason: str = "stop") -> None:
        self.request: dict[str, Any] = {}
        self._response = SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7),
        )
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.request = kwargs
        return self._response


def wire_call(name: str, arguments: str) -> Any:
    function = SimpleNamespace(name=name, arguments=arguments)
    return SimpleNamespace(id="call_1", type="function", function=function)


async def test_tool_call_round_trip_maps_dotted_names() -> None:
    message = SimpleNamespace(
        content=None, tool_calls=[wire_call("code__owners", '{"service": "billing"}')]
    )
    client = FakeClient(message, "tool_calls")
    model = ChatCompletionsModel(model="m", client=client)  # type: ignore[arg-type]

    turn = await model.turn([Message("user", "who owns billing?")], [TOOL])

    assert turn.tool_calls == (ToolCall("call_1", "code.owners", {"service": "billing"}),)
    assert (turn.usage.input_tokens, turn.usage.output_tokens) == (11, 7)
    assert client.request["tools"][0]["function"]["name"] == "code__owners"


async def test_history_with_tool_result_is_sent_in_wire_format() -> None:
    client = FakeClient(SimpleNamespace(content="team-eng-billing", tool_calls=None))
    model = ChatCompletionsModel(model="m", client=client)  # type: ignore[arg-type]
    call = ToolCall("call_1", "code.owners", {"service": "billing"})

    turn = await model.turn(
        [
            Message("user", "who owns billing?"),
            Message("assistant", tool_calls=(call,)),
            Message("tool", "* @foo/team-eng-billing", tool_call_id="call_1"),
        ],
        [TOOL],
    )

    assert turn.text == "team-eng-billing"
    sent = client.request["messages"]
    assert sent[1]["tool_calls"][0]["function"]["name"] == "code__owners"
    assert json.loads(sent[1]["tool_calls"][0]["function"]["arguments"]) == {"service": "billing"}
    assert sent[2] == {
        "role": "tool",
        "content": "* @foo/team-eng-billing",
        "tool_call_id": "call_1",
    }


async def test_malformed_arguments_do_not_crash_the_loop() -> None:
    message = SimpleNamespace(content=None, tool_calls=[wire_call("code__owners", "{not json")])
    model = ChatCompletionsModel(model="m", client=FakeClient(message))  # type: ignore[arg-type]

    turn = await model.turn([Message("user", "x")], [TOOL])

    assert turn.tool_calls[0].arguments == {"_invalid_json": "{not json"}


async def test_scripted_model_replays_turns_and_records_what_it_saw() -> None:
    model = ScriptedModel([Turn(text="one"), Turn(text="two")])
    assert (await model.turn([Message("user", "a")], [])).text == "one"
    assert (await model.turn([Message("user", "b")], [])).text == "two"
    assert model.seen[1][0].content == "b"


def test_rule_based_stand_in_asks_for_the_right_tool_then_reports() -> None:
    owner = rule_based(
        [Message("user", "lee asks in #eng-all:\n@eng-oncall who owns billing?")], []
    )
    assert owner.tool_calls[0].name == "code.owners"
    assert owner.tool_calls[0].arguments == {"service": "billing"}
    ticket = rule_based([Message("user", "@bot open a ticket for the email outage.")], [])
    assert ticket.tool_calls[0].name == "tickets.create"
    assert ticket.tool_calls[0].arguments["subject"] == "the email outage"
    done = rule_based([Message("user", "x"), Message("tool", "created #7", tool_call_id="c")], [])
    assert "created #7" in done.text


def test_rule_based_stand_in_handles_a_ticket_skill_started_from_an_emoji() -> None:
    text = (
        "lee asks in #incidents:\nOpen a ticket in the eng project for the problem discussed "
        "here.\n\nThe message this is about, written by sam:\ncheckout latency is 4x"
    )
    (call,) = rule_based([Message("user", text)], []).tool_calls
    assert call.name == "tickets.create"
    assert call.arguments["subject"] == "checkout latency is 4x"
