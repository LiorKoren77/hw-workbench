from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from pydantic import BaseModel

from app.models import ToolCapability, ToolRunResult


class EmptyParams(BaseModel):
    pass

class ToolAdapter(ABC):
    tool_id: str
    display_name: str
    capability: ToolCapability
    params_model: type[BaseModel] = EmptyParams

    @classmethod
    def params_schema(cls) -> dict:
        return cls.params_model.model_json_schema()

    @abstractmethod
    async def run(
        self, run_id: str, workspace_dir: str, params: dict
    ) -> AsyncIterator[str | ToolRunResult]:
        ...
        """Yields live log lines (str) and finishes by yielding a ToolRunResult."""
        ...
