"""LLM providers for the agent, and the factory that picks one."""

import os

from app.agent.providers.base import (
    LLMSession,
    ProviderError,
    StepResponse,
    ToolCall,
    ToolResults,
    llm_timeout_seconds,
)
from app.agent.specs import ToolSpec

__all__ = [
    "DEFAULT_MODELS",
    "LLMSession",
    "ProviderError",
    "StepResponse",
    "ToolCall",
    "ToolResults",
    "create_llm_session",
    "llm_timeout_seconds",
]

DEFAULT_MODELS = {
    "gemini": "gemini-3.5-flash-lite",
    "anthropic": "claude-haiku-5-5",
    "openai": "gpt-4.1",
}


def detect_default_provider() -> str:
    if os.getenv("AGENT_PROVIDER"):
        return os.environ["AGENT_PROVIDER"].lower()
    if os.getenv("GEMINI_API_KEY"):
        return "gemini"
    if os.getenv("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.getenv("OPENAI_API_KEY"):
        return "openai"
    raise RuntimeError(
        "No LLM provider configured. Set GEMINI_API_KEY, ANTHROPIC_API_KEY, or OPENAI_API_KEY, "
        "or set AGENT_PROVIDER=anthropic after `ant auth login`."
    )


def create_llm_session(
    *,
    provider: str | None,
    model: str | None,
    system_prompt: str,
    messages: list[dict[str, str]],
    tools: list[ToolSpec],
) -> LLMSession:
    resolved_provider = (provider or detect_default_provider()).lower()
    if resolved_provider == "claude":
        resolved_provider = "anthropic"
    if resolved_provider not in DEFAULT_MODELS:
        raise ValueError(f"Unsupported provider: {resolved_provider}")
    resolved_model = model or os.getenv("AGENT_MODEL") or DEFAULT_MODELS[resolved_provider]

    # Imported lazily: each session pulls in only its own SDK.
    try:
        if resolved_provider == "gemini":
            from app.agent.providers.gemini_session import GeminiSession

            return GeminiSession(resolved_model, system_prompt, messages, tools)
        if resolved_provider == "anthropic":
            from app.agent.providers.anthropic_session import AnthropicSession

            return AnthropicSession(resolved_model, system_prompt, messages, tools)
        from app.agent.providers.openai_session import OpenAISession

        return OpenAISession(resolved_model, system_prompt, messages, tools)
    except ImportError as exc:
        # Mostly an environment older than pyproject.toml, but not only: a SOCKS proxy, for
        # one, needs a package of its own, and exc then says which.
        raise ProviderError(
            f"The {resolved_provider} provider cannot start: {str(exc).rstrip('.')}. "
            "If its own package is missing, run `uv sync` in backend/."
        ) from exc
