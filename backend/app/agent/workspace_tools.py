"""Workspace and skill tools the agent can call: argument models and handlers.

Each tool's JSON schema comes from its pydantic args model, so the schema the LLM sees
and the validation applied to its calls cannot drift apart. Unknown arguments are refused.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.agent import policy, skills
from app.agent.specs import ToolSpec, spec_from_model
from app.models import FileNode
from app.services.workspace_service import WorkspaceService

MAX_READ_CHARS = 12000


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListFilesArgs(_Args):
    path: str = Field("", description="Optional relative directory prefix inside workspace/ (default '')")


class ReadFileArgs(_Args):
    path: str = Field(description="Relative file path inside workspace/, e.g. 'rtl/top.sv'")
    start_line: int | None = Field(None, ge=1, description="Optional 1-based start line number")
    end_line: int | None = Field(None, ge=1, description="Optional 1-based inclusive end line number")


class EditFileArgs(_Args):
    path: str = Field(description="Relative file path, e.g. 'rtl/top.sv'")
    old_text: str = Field(description="Exact existing text block (no line numbers)")
    new_text: str = Field(description="Replacement text block")


class WriteFileArgs(_Args):
    path: str = Field(description="Relative file path inside workspace/")
    content: str = Field(description="Full UTF-8 file contents")


class NoArgs(_Args):
    pass


class LoadSkillArgs(_Args):
    name: str = Field(description="Skill name, e.g. 'cocotb-coverage-closure'")


Handler = Callable[[Any, WorkspaceService], dict[str, Any]]


@dataclass(frozen=True)
class WorkspaceTool:
    description: str
    args_model: type[_Args]
    handler: Handler

    def spec(self, name: str) -> ToolSpec:
        return spec_from_model(name, self.description, self.args_model)

    def call(self, args: dict[str, Any], workspace: WorkspaceService) -> dict[str, Any]:
        return self.handler(self.args_model.model_validate(args), workspace)


# ---------------- handlers ----------------

def _flatten_file_tree(node: FileNode, prefix: str = "") -> list[dict[str, str]]:
    """Flatten a FileNode tree into compact {path, kind} entries under prefix."""
    norm_prefix = prefix.strip().strip("/")
    if norm_prefix == ".":
        norm_prefix = ""

    def _matches(path: str) -> bool:
        return not norm_prefix or path == norm_prefix or path.startswith(norm_prefix + "/")

    items: list[dict[str, str]] = []

    def _walk(curr: FileNode) -> None:
        if curr.path and _matches(curr.path):  # skip the synthetic root (path == "")
            items.append({"path": curr.path, "kind": curr.kind})
        for child in curr.children or []:
            _walk(child)

    _walk(node)
    return items


def _list_files(args: ListFilesArgs, ws: WorkspaceService) -> dict[str, Any]:
    entries = _flatten_file_tree(ws.get_file_tree(), args.path)
    return {"ok": True, "count": len(entries), "entries": entries}


def _numbered_slice(lines: list[str], start: int, end: int) -> tuple[str, bool]:
    """Lines start..end prefixed with their numbers, cut at MAX_READ_CHARS."""
    text = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1))
    if len(text) <= MAX_READ_CHARS:
        return text, False
    return text[:MAX_READ_CHARS] + "\n... [truncated — pass start_line/end_line to inspect further]", True


def _read_file(args: ReadFileArgs, ws: WorkspaceService) -> dict[str, Any]:
    policy.check_readable(args.path)
    lines = ws.read_file(args.path).splitlines()
    start = args.start_line or 1
    end = min(len(lines), args.end_line or len(lines))
    content, truncated = _numbered_slice(lines, start, end)
    return {
        "ok": True,
        "path": args.path,
        "total_lines": len(lines),
        "range": [start, end],
        "truncated": truncated,
        "content": content,
    }


def _edit_file(args: EditFileArgs, ws: WorkspaceService) -> dict[str, Any]:
    info = ws.edit_file(args.path, args.old_text, args.new_text, check=policy.check_write)
    return {"ok": True, "action": "edited", **info}


def _write_file(args: WriteFileArgs, ws: WorkspaceService) -> dict[str, Any]:
    info = ws.write_file(args.path, args.content, check=policy.check_write)
    return {"ok": True, "action": "written", **info}


def _get_soc_spec(_args: NoArgs, ws: WorkspaceService) -> dict[str, Any]:
    return {"ok": True, "path": "spec/soc_spec.json", "soc_spec": ws.get_soc_spec().model_dump()}


def _load_skill(args: LoadSkillArgs, _ws: WorkspaceService) -> dict[str, Any]:
    skill = skills.load_skill(args.name)
    return {"ok": True, "skill": skill.name, "instructions": skill.body}


# ---------------- registry ----------------

WORKSPACE_TOOLS: dict[str, WorkspaceTool] = {
    "list_files": WorkspaceTool(
        "List files and directories inside workspace/. "
        "Pass an optional relative folder (e.g. 'rtl', 'tb', 'spec') or omit for the full tree.",
        ListFilesArgs,
        _list_files,
    ),
    "read_file": WorkspaceTool(
        "Read a UTF-8 text file (.sv, .py, .json, coverage report) inside workspace/. "
        "Supports optional line slicing for large RTL or report files.",
        ReadFileArgs,
        _read_file,
    ),
    "edit_file": WorkspaceTool(
        "Edit an existing .sv/.py/.json file in workspace/ by replacing an exact unique "
        "text block (`old_text`) with `new_text`. Prefer this over write_file for existing files. "
        "Always read_file first so old_text matches verbatim (without line-number prefixes).",
        EditFileArgs,
        _edit_file,
    ),
    "write_file": WorkspaceTool(
        "Create a new file (e.g. a new .sv module or cocotb test_*.py) or completely rewrite "
        "a small file inside workspace/.",
        WriteFileArgs,
        _write_file,
    ),
    "get_soc_spec": WorkspaceTool(
        "Read and validate spec/soc_spec.json from workspace/.",
        NoArgs,
        _get_soc_spec,
    ),
    "load_skill": WorkspaceTool(
        "Load the full instructions of a skill listed in the system prompt's Skills section. "
        "Call it before starting a task that matches the skill's description.",
        LoadSkillArgs,
        _load_skill,
    ),
}
