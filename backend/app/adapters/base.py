from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import AsyncIterator

from pydantic import BaseModel, ConfigDict

from app.models import Diagnostic, ToolCapability, ToolRunResult
from app.services.tool_jail import cut

MAX_DIAGNOSTICS = 100  # listed of each severity; the rest are counted
MAX_MESSAGE_CHARS = 2000
MAX_FILE_CHARS = 1000


class DiagnosticList:
    """The diagnostics of one run, in order: the first MAX_DIAGNOSTICS of each severity, with
    long texts cut, and the number of all of them. A design can print any number."""

    def __init__(self) -> None:
        self.listed: list[Diagnostic] = []
        self.counts: Counter[str] = Counter()

    def add(self, d: Diagnostic) -> None:
        self.counts[d.severity] += 1
        if self.counts[d.severity] <= MAX_DIAGNOSTICS:
            # The file too: a tool prints whatever name a `line directive gives.
            self.listed.append(d.model_copy(update={
                "message": cut(d.message, MAX_MESSAGE_CHARS),
                "file": d.file and cut(d.file, MAX_FILE_CHARS),
            }))

    @property
    def total(self) -> int:
        return self.counts.total()

    def note(self) -> str:
        """For the summary, when not all are listed."""
        if self.total == len(self.listed):
            return ""
        counts = " and ".join(f"{n} {severity}(s)" for severity, n in self.counts.items())
        return f" There were {counts}; the first {MAX_DIAGNOSTICS} of each are listed."


class ToolParams(BaseModel):
    """Base of every tool's params. An unknown name is an error: ignored, the run would check
    something else than asked (verilator_lint takes `files`, bsc_compile `file`)."""

    model_config = ConfigDict(extra="forbid")


class EmptyParams(ToolParams):
    pass


# json_schema_extra of an option that only the user may set, in the UI: the agent is not
# offered it, and a call from the agent that has it is refused.
USER_ONLY = {"user_only": True}


def user_only_params(model: type[BaseModel]) -> set[str]:
    return {name for name, f in model.model_fields.items()
            if isinstance(f.json_schema_extra, dict) and f.json_schema_extra.get("user_only")}


class ToolAdapter(ABC):
    tool_id: str
    display_name: str
    capability: ToolCapability
    params_model: type[BaseModel] = EmptyParams
    heavy: bool = False  # runs under tool_jail.heavy_tool_slot, so one at a time
    enabled_by_default: bool = True  # when tools.yaml does not name it
    # The run service stops a run that takes longer, from when the tool starts to work on it: one
    # that never ends would keep its place on the server, and a heavy one also the slot. Below
    # agent.tools.EDA_TIMEOUT_SEC, so that the agent gets the result that says so.
    time_limit_s: float = 295.0
    time_limit_hint: str = ""  # what to look for then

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
