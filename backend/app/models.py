from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel


class ToolCapability(str, Enum):
    SIMULATOR = "simulator"
    LINTER = "linter"
    FORMAL = "formal"
    SYNTHESIS = "synthesis"
    GENERATOR = "generator"

class Diagnostic(BaseModel):
    severity: Literal["info", "warning", "error"]
    file: str | None = None
    line: int | None = None
    message: str

class ToolRunResult(BaseModel):
    run_id: str
    tool_id: str
    capability: ToolCapability
    status: Literal["running", "passed", "failed"]
    summary: str = ""
    diagnostics: list[Diagnostic] = []
    artifacts: dict[str, str] = {}   # e.g., {"fst": "runs/123/wave.fst"}
    metadata: dict[str, Any] = {}

class FileNode(BaseModel):
    name: str
    path: str
    kind: Literal["file", "dir"]
    children: list["FileNode"] = []

class ClockDomain(BaseModel):
    name: str
    freq_mhz: float

class SignalDef(BaseModel):
    name: str
    width: int = 1
    dir: Literal["m2s", "s2m"]

class ProtocolSpec(BaseModel):
    description: str = ""
    signals: list[SignalDef] = []

class BusInterface(BaseModel):
    name: str
    protocol: str = "axi4_lite"
    role: Literal["master", "slave"]
    prefix: str

class BusConnection(BaseModel):
    name: str
    protocol: str = "axi4_lite"
    from_block: str
    from_if: str
    to_block: str
    to_if: str

class SoCBlock(BaseModel):
    id: str
    type: str
    module: str | None = None
    clock: str
    clock_port: str = "clk"
    reset_port: str = "rst_n"
    role: Literal["master", "slave", "bridge"]
    bus: str
    base_addr: str | None = None
    size: str | None = None
    parameters: dict[str, int | str] = {}
    interfaces: list[BusInterface] = []

class SoCSpec(BaseModel):
    name: str
    clocks: list[ClockDomain] = []
    blocks: list[SoCBlock] = []
    connections: list[BusConnection] = []

