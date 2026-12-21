"""The interface every LLM provider session implements."""

import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

# Non-streaming requests send nothing until the whole reply is ready, so this must cover a long
# answer (MAX_TOKENS-sized), not just network latency.
DEFAULT_LLM_TIMEOUT_S = 300.0


def llm_timeout_seconds() -> float:
    """Per-request LLM timeout and per-step deadline: AGENT_LLM_TIMEOUT seconds, else the default."""
    try:
        value = float(os.getenv("AGENT_LLM_TIMEOUT", ""))
    except ValueError:
        return DEFAULT_LLM_TIMEOUT_S
    return value if value > 0 else DEFAULT_LLM_TIMEOUT_S


class ProviderError(RuntimeError):
    """The provider answered with something the agent cannot use (no candidates, no choices, ...).

    The message is shown to the user as the turn's error, so keep it readable.
    """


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
