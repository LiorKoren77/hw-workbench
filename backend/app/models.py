from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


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

# The SoC generator copies these names into SystemVerilog, so each one must be a plain
# identifier: anything else could inject code (a name like `clk; initial $system(...)`).
Ident = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$", max_length=64)]
# Free text that ends up in a // comment: one line, no backslash.
CommentText = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_ .,:()+\-]*$", max_length=100)]
# A parameter value given as a string: a number or identifier such as 8, 32'h1000, WIDTH.
ParamText = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_']+$", max_length=64)]
# With its 0x: "10000000" could be meant as either.
AddressText = Annotated[str, StringConstraints(pattern=r"^0[xX][0-9A-Fa-f_]+$", max_length=40)]
SizeText = Annotated[str, StringConstraints(pattern=r"^\s*\d+\s*[A-Za-z]{0,2}\s*$", max_length=20)]


class SpecModel(BaseModel):
    """A part of the files in spec/. An unknown name in them is an error: a misspelled one would
    be ignored, and the RTL would come out without what it says."""

    model_config = ConfigDict(extra="forbid")


class ClockDomain(SpecModel):
    name: Ident
    freq_mhz: float

class SignalDef(SpecModel):
    name: Ident
    width: int = Field(default=1, ge=1)
    dir: Literal["m2s", "s2m"]

class ProtocolSpec(SpecModel):
    description: str = ""
    signals: list[SignalDef] = []

class BusInterface(SpecModel):
    name: Ident
    protocol: Ident = "axi4_lite"
    role: Literal["master", "slave"]
    prefix: Ident

class BusConnection(SpecModel):
    name: Ident
    protocol: Ident = "axi4_lite"
    from_block: Ident
    from_if: Ident
    to_block: Ident
    to_if: Ident

class SoCBlock(SpecModel):
    id: Ident
    type: Ident
    module: Ident | None = None
    clock: Ident
    clock_port: Ident = "clk"
    reset_port: Ident = "rst_n"
    role: Literal["master", "slave", "bridge"]
    bus: Ident
    base_addr: AddressText | None = None
    size: SizeText | None = None
    parameters: dict[Ident, int | ParamText] = {}
    interfaces: list[BusInterface] = []

class SoCSpec(SpecModel):
    name: CommentText
    clocks: list[ClockDomain] = []
    blocks: list[SoCBlock] = []
    connections: list[BusConnection] = []

