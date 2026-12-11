"""The interface every LLM provider session implements."""

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass
class ToolCall:
    call_id: str
    name: str
    # None when the model sent arguments that are not a JSON object; dispatch refuses the call.
    args: dict[str, Any] | None


@dataclass
class StepResponse:
    text: str
    tool_calls: list[ToolCall]


ToolResults = list[tuple[ToolCall, dict[str, Any]]]


class LLMSession(ABC):
    """One conversation with a model: call step() until it stops asking for tools."""

    @abstractmethod
    async def step(self) -> StepResponse: ...

    @abstractmethod
    def add_tool_results(self, results: ToolResults) -> None: ...


def parse_json_args(raw: str | None) -> dict[str, Any] | None:
    """Tool arguments sent as a JSON string; None if they are not a JSON object."""
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None
