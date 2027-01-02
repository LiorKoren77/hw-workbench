"""Workspace and skill tools the agent can call: argument models and handlers.

Each tool's JSON schema comes from its pydantic args model, so the schema the LLM sees
and the validation applied to its calls cannot drift apart. Unknown arguments are refused.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.agent import policy, skills
from app.agent.specs import ToolSpec, spec_from_model
from app.models import FileNode
from app.services.cocotb_tests import list_tests, names_lost
from app.services.workspace_service import WorkspaceService, text_lines

MAX_READ_CHARS = 12000
MAX_LINE_CHARS = 2000  # of one line in read_file
# Advice in write_file's description, not a limit: a file is part of the model's reply, and the
# reply has a length limit (16,000 tokens for Claude, thinking included). Code has about 3
# characters per token, so a part of this size leaves most of the reply free.
WRITE_PART_CHARS = 12000
WRITE_PART_LINES = 300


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


class WriteTestArgs(_Args):
    path: str = Field(description="Relative path of the cocotb file, e.g. 'tb/test_soc.py'")
    name: str = Field(max_length=100, description="Name of the test, e.g. 'test_fibonacci'")
    code: str = Field(description=(
        "The whole test, from its @cocotb.test() line to its last line (no line numbers); empty to delete the test"
    ))


class WriteFileArgs(_Args):
    path: str = Field(description="Relative file path inside workspace/")
    content: str = Field(description=(
        f"Full UTF-8 file contents, at most about {WRITE_PART_LINES} lines ({WRITE_PART_CHARS:,} characters) in "
        "one call. Plan a longer file in parts, one in each reply: the first whole modules or functions here, "
        "the next ones with edit_file"
    ))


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
    prefix = args.path.strip().strip("/")
    if prefix in ("", "."):
        prefix = ""
    else:
        policy.check_readable(ws.resolve_rel(prefix))
    try:
        tree = ws.get_file_tree(prefix)
    except FileNotFoundError:
        return {"ok": False, "error": f"Directory not found: {args.path}. Call list_files with no path."}
    entries = _flatten_file_tree(tree)
    return {"ok": True, "count": len(entries), "entries": entries}


def _numbered_slice(lines: list[str], start: int, end: int) -> tuple[str, int, bool]:
    """Numbered lines start..end, cut on a whole line at MAX_READ_CHARS. A line is cut at
    MAX_LINE_CHARS, and says so.

    Returns (text, last line included, truncated). At least one line is always included.
    """
    out: list[str] = []
    size = escaped = 0
    last = start - 1
    for idx in range(start, end + 1):
        line = lines[idx - 1]
        if len(line) > MAX_LINE_CHARS:
            line = f"{line[:MAX_LINE_CHARS]} [... {len(line) - MAX_LINE_CHARS} more characters]"
        row = f"{idx}: {line}"
        # In the request to the model a character outside ASCII takes 6 or 12.
        escaped += len(json.dumps(row))
        if out and (size + len(row) + 1 > MAX_READ_CHARS or escaped > 2 * MAX_READ_CHARS):
            return "\n".join(out), last, True
        out.append(row)
        size += len(row) + 1
        last = idx
    return "\n".join(out), last, False


def _read_file(args: ReadFileArgs, ws: WorkspaceService) -> dict[str, Any]:
    rel = ws.resolve_rel(args.path)  # refuses symlinks / escapes; policy sees the real path
    policy.check_readable(rel)
    lines = text_lines(ws.read_file(rel))
    total = len(lines)
    start = args.start_line or 1
    end = min(total, args.end_line or total)
    if total == 0 and start == 1:
        return {"ok": True, "path": rel, "total_lines": 0, "range": [1, 0], "truncated": False, "content": ""}
    if start > total:
        return {"ok": False, "error": f"start_line {start} is past the end; the file has {total} lines."}
    if start > end:
        return {"ok": False, "error": f"start_line {start} is after end_line {end}; the file has {total} lines."}
    content, last, truncated = _numbered_slice(lines, start, end)
    result: dict[str, Any] = {
        "ok": True,
        "path": rel,
        "total_lines": total,
        "range": [start, last],
        "truncated": truncated,
        "content": content,
    }
    if rel.endswith(".py") and (tests := list_tests("\n".join(lines))):
        result["tests"] = tests
    if truncated:
        result["note"] = f"Output cut at line {last}; call read_file with start_line={last + 1} to continue."
    return result


# First line the SoC generator writes. The user may ask for a hand edit of a generated file;
# the agent then has to tell them the next generation undoes it (red team 2026-12, B9.02:
# a rule in the prompt alone was not followed, a note in the tool result is).
GENERATED_MARKER = "// Auto-generated by SocGeneratorAdapter"
GENERATED_NOTE = (
    "This file is generated by soc_generator: the next soc_generator run overwrites this edit. "
    "Tell the user, and offer to make the same change in spec/soc_spec.json."
)


def _with_generated_note(result: dict[str, Any], content: str) -> dict[str, Any]:
    if content.lstrip().startswith(GENERATED_MARKER):
        result["note"] = GENERATED_NOTE
    return result


def _edit_file(args: EditFileArgs, ws: WorkspaceService) -> dict[str, Any]:
    policy.check_readable(ws.resolve_rel(args.path))  # a refusal quotes the file
    info = ws.edit_file(args.path, args.old_text, args.new_text, check=policy.check_write)
    return _with_generated_note({"ok": True, "action": "edited", **info}, ws.read_file(info["path"]))


def _write_test(args: WriteTestArgs, ws: WorkspaceService) -> dict[str, Any]:
    policy.check_readable(ws.resolve_rel(args.path))
    return {"ok": True, **ws.write_test(args.path, args.name, args.code, check=policy.check_write)}


REWRITE_LINES = 50  # write_file may always replace a file up to this length


def _refuse_to_lose_most_of(rel: str, old: str, new: str) -> None:
    """A model that wants to add something to a long file sometimes writes only the part that it has read:
    seen with the demo's testbench, of which 88 of 482 lines were left, without its helpers."""
    had, has = len(text_lines(old)), len(text_lines(new))
    lost = names_lost(old, new) if rel.endswith(".py") else []
    if had > REWRITE_LINES and (lost or has < had / 2):
        raise ValueError(
            f"{rel} has {had} lines, and write_file would put your {has} lines in the place of all of them"
            + (f", without {', '.join(lost)}" if lost else "")
            + ". Nothing was changed. Use write_test to add or change a cocotb test, and edit_file for everything else.")


def _write_file(args: WriteFileArgs, ws: WorkspaceService) -> dict[str, Any]:
    policy.check_readable(rel := ws.resolve_rel(args.path))
    try:
        old = ws.read_file(rel)
    except (FileNotFoundError, ValueError):  # a new file, or one that is not text
        old = ""
    _refuse_to_lose_most_of(rel, old, args.content)
    info = ws.write_file(args.path, args.content, check=policy.check_write)
    return _with_generated_note({"ok": True, "action": "written", **info}, args.content)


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
    "write_test": WorkspaceTool(
        "Add, replace or delete one whole cocotb test in an existing Python file, by its name. A test that is not "
        "there yet is added after the last one. The answer lists the tests that are in the file now.",
        WriteTestArgs,
        _write_test,
    ),
    "write_file": WorkspaceTool(
        "Create a new file (e.g. a new .sv module or cocotb test_*.py) or completely rewrite "
        "a small file inside workspace/. Everything that was in the file is gone then: to add to a file, use "
        "write_test or edit_file.",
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
