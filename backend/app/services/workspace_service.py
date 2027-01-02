import json
import os
import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from app.models import FileNode, SoCSpec
from app.services.cocotb_tests import change_test, list_tests
from app.services.tool_jail import cut, is_temporary, read_beneath, write_beneath

IGNORED_DIRS = {".git", "__pycache__", "build", "node_modules", ".venv"}
ALLOWED_WRITE_EXTENSIONS = {".sv", ".svh", ".v", ".vh", ".bs", ".py", ".json", ".md", ".txt"}
# A tool can leave a waveform or report of up to 1 GiB in the workspace, and a file is read whole
# (also for a few of its lines). Hand-written sources are far below this.
MAX_READ_BYTES = 1024 * 1024
# Lower: the write checks take seconds for a megabyte, and nothing else runs meanwhile.
MAX_WRITE_BYTES = 256 * 1024

# Repo root is four levels up from this file: services -> app -> backend -> repo.
# Anchoring here keeps the workspace the same no matter which directory the server starts in.
DEFAULT_WORKSPACE_DIR = Path(__file__).resolve().parents[3] / "workspace"

# Called with (relative path, new file content) before a write; raises to refuse it.
WriteCheck = Callable[[str, str], None]


def text_lines(text: str) -> list[str]:
    """The lines of a text, counted as the EDA tools count them: only \\n ends a line.
    (splitlines() also ends one at a form feed and at some Unicode characters.)"""
    lines = text.split("\n")
    return lines if lines[-1] else lines[:-1]


def _line_of(text: str, at: int) -> int:
    return text.count("\n", 0, at) + 1


def _replace_shown(raw: str, start: int, old_text: str, new_text: str) -> str:
    """raw with new_text in place of old_text, which is at start in the text that the agent reads
    (raw with \\r\\n as \\n). The new lines end as the line they go to; all others stay as they are."""
    shown = raw.replace("\r\n", "\n")
    crlf = [line.endswith("\r") for line in raw.split("\n")[:-1]]  # for each line that has an end

    def in_raw(at: int) -> int:
        return at + sum(crlf[:shown.count("\n", 0, at)])

    here = min(shown.count("\n", 0, start), len(crlf) - 1)
    if crlf and crlf[here]:
        new_text = new_text.replace("\n", "\r\n")
    return raw[:in_raw(start)] + new_text + raw[in_raw(start + len(old_text)):]


_NUMBERED = re.compile(r"(\d+):(?: |$)")  # how read_file starts each line


def _numbers(text: str) -> list[int]:
    """read_file's line numbers, if text was copied with them: on every line, each one more than the
    last. (Arms of a case statement can look like that too, so the caller compares the place.)"""
    found = [_NUMBERED.match(line) for line in text.strip("\n").split("\n")]
    numbers = [int(m[1]) for m in found if m]
    return numbers if len(numbers) == len(found) and numbers == list(range(numbers[0], numbers[0] + len(numbers))) else []


def _without_numbers(text: str) -> str:
    return "\n".join(_NUMBERED.sub("", line, count=1) for line in text.split("\n"))


def _find_lines(content: str, wanted: str) -> list[tuple[int, int]]:
    """Where the whole lines of wanted are in content, as (start, end), whatever spaces a line ends with."""
    lines = content.split("\n")
    bare = "\n" + "\n".join(line.rstrip() for line in lines) + "\n"
    want = "\n" + "\n".join(line.rstrip() for line in wanted.removesuffix("\n").split("\n")) + "\n"
    if not want.strip():
        return []
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)
    found, at, count = [], bare.find(want), want.count("\n") - 1
    while at >= 0 and len(found) < 2:
        first = bare.count("\n", 0, at)
        found.append((starts[first], starts[first + count] - 1))
        at = bare.find(want, at + 1)
    return found


def _lines_at(content: str, number: int, wanted: str) -> list[tuple[int, int]]:
    """The same for lines copied with their numbers: only the place that the first number names."""
    lines, want = content.split("\n"), wanted.split("\n")
    here = lines[number - 1:number - 1 + len(want)] if number else []
    if [line.rstrip() for line in here] != [line.rstrip() for line in want]:
        return []
    start = sum(len(line) + 1 for line in lines[:number - 1])
    return [(start, start + sum(len(line) + 1 for line in here) - 1)]


def _nearest(content: str, wanted: str) -> str:
    """For a text that is not in content: where most of its lines are, and the first that differs."""
    lines, want = text_lines(content), wanted.strip("\n").split("\n")
    places: dict[str, list[int]] = {}
    for i, line in enumerate(lines):
        places.setdefault(line.strip(), []).append(i)
    votes = Counter(at - i for i, line in enumerate(want) if line.strip() for at in places.get(line.strip(), [])[:50])
    if not votes:
        return "No line of it is in the file."
    shift = max(votes, key=lambda s: (votes[s], -s))
    for i, line in enumerate(want):
        have = lines[i + shift] if 0 <= i + shift < len(lines) else ""
        if have.rstrip() != line.rstrip():
            return (f"The nearest text starts at line {max(shift, 0) + 1}. Line {max(i + shift, 0) + 1} of the file is "
                    f"{cut(have, 200)!r}, and old_text has {cut(line, 200)!r}.")
    return f"The nearest text starts at line {shift + 1}."


class WorkspaceService:
    def __init__(self, workspace_dir: str | Path = DEFAULT_WORKSPACE_DIR) -> None:
        self._root = Path(workspace_dir).resolve()

    def get_file_tree(self, rel_dir: str = "") -> FileNode:
        """Tree of the workspace, or of one subfolder. Symlinks are never listed or followed."""
        self._root.mkdir(parents=True, exist_ok=True)
        if not rel_dir.strip().strip("/") or rel_dir.strip() == ".":
            return self._scan_dir(self._root)
        target = self._safe_path(rel_dir)
        if any(part in IGNORED_DIRS for part in target.relative_to(self._root).parts):
            raise PermissionError(f"Protected path: {rel_dir}")
        if not target.is_dir():
            raise FileNotFoundError(f"Directory not found: {rel_dir}")
        return self._scan_dir(target)

    def _scan_dir(self, path: Path) -> FileNode:
        children: list[FileNode] = []
        for entry in sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name)):
            # Symlinks are skipped entirely: following them can loop forever or leave the workspace.
            if entry.name in IGNORED_DIRS or entry.is_symlink() or is_temporary(entry.name):
                continue
            rel = entry.relative_to(self._root).as_posix()
            if entry.is_dir():
                children.append(self._scan_dir(entry))
            else:
                children.append(FileNode(name=entry.name, path=rel, kind="file"))

        rel_self = "" if path == self._root else path.relative_to(self._root).as_posix()
        return FileNode(name=path.name, path=rel_self, kind="dir", children=children)

    def _safe_path(self, rel_path: str) -> Path:
        """Absolute path for rel_path, refusing escapes and any symlink along the way.

        Every component under the root is checked with is_symlink(), so a link can't be used to
        reach a file whose real name/extension differs from the one the policy checks saw.
        """
        lexical = Path(os.path.normpath(self._root / rel_path))
        if not lexical.is_relative_to(self._root):
            raise PermissionError(f"Path escapes workspace: {rel_path}")
        cur = self._root
        for part in lexical.relative_to(self._root).parts:
            cur = cur / part
            if cur.is_symlink():
                raise PermissionError(f"Symlinks are not allowed in workspace paths: {rel_path}")
        if not cur.resolve().is_relative_to(self._root):
            raise PermissionError(f"Path escapes workspace: {rel_path}")
        return lexical

    def resolve_rel(self, rel_path: str) -> str:
        """Normalized workspace-relative path (symlink-free), for policy checks."""
        return self._safe_path(rel_path).relative_to(self._root).as_posix()

    def read_file(self, rel_path: str, errors: str = "replace") -> str:
        """The text of a file, with \\r\\n as \\n; ValueError if it is over MAX_READ_BYTES or a binary file."""
        return self._read_raw(rel_path, errors).replace("\r\n", "\n")

    def _read_raw(self, rel_path: str, errors: str) -> str:
        target = self._safe_path(rel_path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {rel_path}")
        data = read_beneath(self._root, target.relative_to(self._root).as_posix(), MAX_READ_BYTES)
        if b"\0" in data:
            raise ValueError(f"{target.name}: a binary file, not text")
        return data.decode("utf-8", errors=errors)

    @staticmethod
    def _check_size(target: Path, content: str) -> None:
        size = len(content.encode("utf-8", errors="replace"))
        if size > MAX_WRITE_BYTES:
            raise ValueError(
                f"{target.name} would have {size // 1024} KiB; the limit for a written or edited "
                f"file is {MAX_WRITE_BYTES // 1024} KiB. Split it into several files."
            )

    def _resolve_writable_path(self, rel_path: str) -> Path:
        target = self._safe_path(rel_path)
        rel_parts = target.relative_to(self._root).parts
        if not rel_parts or any(part in IGNORED_DIRS or part.startswith(".") for part in rel_parts):
            raise PermissionError(f"Cannot write inside protected/hidden path: {rel_path}")

        if target.suffix.lower() not in ALLOWED_WRITE_EXTENSIONS:
            raise PermissionError(
                f"Extension '{target.suffix}' is not writable by agent. "
                f"Allowed: {sorted(ALLOWED_WRITE_EXTENSIONS)}"
            )
        return target

    def write_file(self, rel_path: str, content: str, check: WriteCheck | None = None) -> dict:
        """Create a new file or overwrite an existing file inside workspace/."""
        target = self._resolve_writable_path(rel_path)
        self._check_size(target, content)
        if check:
            check(target.relative_to(self._root).as_posix(), content)
        data = content.encode("utf-8")  # first: half of an emoji fails here
        created = not target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        write_beneath(self._root, target.relative_to(self._root).as_posix(), data)
        return {
            "path": target.relative_to(self._root).as_posix(),
            "created": created,
            "lines": len(text_lines(content)),
        }

    def edit_file(
        self, rel_path: str, old_text: str, new_text: str, check: WriteCheck | None = None
    ) -> dict:
        """Replace a unique block of text in an existing file inside workspace/."""
        target = self._resolve_writable_path(rel_path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {rel_path}")
        if not old_text:
            raise ValueError("old_text must not be empty.")

        raw = self._read_raw(rel_path, errors="strict")
        content = raw.replace("\r\n", "\n")
        new_text = new_text.replace("\r\n", "\n")
        if old_text not in content:  # it is there as read_file shows it, or with the file's own line ends
            old_text = old_text.replace("\r\n", "\n")
        start = content.find(old_text)
        if start < 0:  # copied with the line numbers, or without the spaces at the end of a line
            bare, numbers = old_text, []
            found = _find_lines(content, bare)
            if not found and (numbers := _numbers(old_text)):
                bare = _without_numbers(old_text.strip("\n"))  # an empty line of the file has its number
                found = _lines_at(content, numbers[0], bare)
            if not found:
                raise ValueError(
                    f"old_text was not found in {rel_path}. {_nearest(content, bare)} Nothing was changed. Read that "
                    "place with read_file and try again; for a whole cocotb test, use write_test.")
            if len(found) > 1:
                raise ValueError(f"old_text is not unique: it matches at line {_line_of(content, found[0][0])} and at line "
                                 f"{_line_of(content, found[1][0])}. Include a few surrounding context lines to make it unique.")
            if numbers and _numbers(new_text)[:1] == numbers[:1]:
                new_text = _without_numbers(new_text)
            start, end = found[0]
            old_text = content[start:end + (old_text.endswith("\n") and end < len(content))]
        # From the next character on, so that a match which overlaps the first one counts too.
        again = content.find(old_text, start + 1)
        if again >= 0:
            raise ValueError(
                f"old_text is not unique: it matches at line {_line_of(content, start)} and at line "
                f"{_line_of(content, again)}. Include a few surrounding context lines to make it unique."
            )

        return self._put_edited(target, _replace_shown(raw, start, old_text, new_text), check)

    def write_test(self, rel_path: str, name: str, code: str, check: WriteCheck | None = None) -> dict:
        """Put code in the place of the cocotb test called name, add it if there is none, delete the test if code is empty."""
        target = self._resolve_writable_path(rel_path)
        if target.suffix != ".py":
            raise ValueError(f"{rel_path} is not a Python file: use edit_file.")
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {rel_path}")
        raw = self._read_raw(rel_path, errors="strict")
        code = code.replace("\r\n", "\n")
        if _numbers(code):
            code = _without_numbers(code)
        action, start, old_text, new_text = change_test(raw.replace("\r\n", "\n"), name, code)
        updated = _replace_shown(raw, start, old_text, new_text)
        return {"action": action, **self._put_edited(target, updated, check), "tests": list_tests(updated.replace("\r\n", "\n"))}

    def _put_edited(self, target: Path, updated: str, check: WriteCheck | None) -> dict:
        self._check_size(target, updated)
        if check:
            check(target.relative_to(self._root).as_posix(), updated)
        write_beneath(self._root, target.relative_to(self._root).as_posix(), updated.encode("utf-8"))
        return {
            "path": target.relative_to(self._root).as_posix(),
            "lines": len(text_lines(updated)),
        }

    def get_soc_spec(self) -> SoCSpec:
        spec_path = self._root / "spec" / "soc_spec.json"
        if not spec_path.is_file():
            raise FileNotFoundError("spec/soc_spec.json not found in workspace")
        data = json.loads(self.read_file("spec/soc_spec.json", errors="strict"))
        return SoCSpec.model_validate(data)
