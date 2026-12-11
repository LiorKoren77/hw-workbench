"""Provider-neutral tool descriptions sent to the LLM."""

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    json_schema: dict[str, Any]


def clean_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Ensure a clean JSON Schema object accepted by Gemini, Anthropic, and OpenAI."""
    cleaned = dict(schema)
    cleaned.pop("$schema", None)
    cleaned.pop("title", None)
    cleaned.pop("additionalProperties", None)  # unknown args are still rejected server-side
    cleaned.setdefault("type", "object")
    cleaned.setdefault("properties", {})
    return cleaned


def spec_from_model(name: str, description: str, args_model: type[BaseModel]) -> ToolSpec:
    return ToolSpec(name, description, clean_schema(args_model.model_json_schema()))
