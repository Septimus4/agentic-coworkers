"""Provider-agnostic model interface and its adapters."""

from coworkers.model.base import Message, Model, ToolCall, ToolSpec, Turn, Usage
from coworkers.model.chat import ChatCompletionsModel
from coworkers.model.scripted import ScriptedModel

__all__ = [
    "ChatCompletionsModel",
    "Message",
    "Model",
    "ScriptedModel",
    "ToolCall",
    "ToolSpec",
    "Turn",
    "Usage",
]
