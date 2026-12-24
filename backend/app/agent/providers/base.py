"""The interface every LLM provider session implements."""

import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Literal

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
    # The reply ended early and this call is the last thing in it, so args may be only the
    # beginning of what the model meant. The agent does not run it.
    cut: bool = False


@dataclass
class StepResponse:
    text: str
    tool_calls: list[ToolCall]
    # Why the reply ended before the model was done: "length" (the limit for one reply),
    # "context" (the whole chat no longer fits the model) or "stopped" (a refusal, a filter, ...).
    ended_early: Literal["length", "context", "stopped"] | None = None


ToolResults = list[tuple[ToolCall, dict[str, Any]]]


class LLMSession(ABC):
    """One conversation with a model: call step() until it stops asking for tools."""

    @abstractmethod
    async def step(self) -> StepResponse:
        """The model's next reply. One without text and tool calls is not kept in the
        conversation: a model does not go on from it, and Claude refuses to get it back."""

    @abstractmethod
    def add_tool_results(self, results: ToolResults) -> None: ...

    @abstractmethod
    def add_user_text(self, text: str) -> None:
        """To ask again after a reply without text and tool calls."""


def parse_json_args(raw: str | None) -> dict[str, Any] | None:
    """Tool arguments sent as a JSON string; None if they are not a JSON object."""
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None
