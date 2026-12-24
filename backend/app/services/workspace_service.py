import io
import json
import os
from collections.abc import Callable
from pathlib import Path

from app.models import FileNode, SoCSpec
from app.services.tool_jail import is_temporary, read_beneath, write_beneath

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
        """The text of a file; ValueError if it is over MAX_READ_BYTES or a binary file."""
        target = self._safe_path(rel_path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {rel_path}")
        data = read_beneath(self._root, target.relative_to(self._root).as_posix(), MAX_READ_BYTES)
        if b"\0" in data:
            raise ValueError(f"{target.name}: a binary file, not text")
        # As open() reads text: \r\n becomes \n.
        return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors=errors).read()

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
            "lines": len(content.splitlines()),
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

        content = self.read_file(rel_path, errors="strict")
        occurrences = content.count(old_text)
        if occurrences == 0:
            raise ValueError(
                "old_text was not found verbatim. Call read_file first and match whitespace/lines exactly."
            )
        if occurrences > 1:
            raise ValueError(
                f"old_text matched {occurrences} locations. Include a few surrounding context lines to make it unique."
            )

        updated = content.replace(old_text, new_text, 1)
        self._check_size(target, updated)
        if check:
            check(target.relative_to(self._root).as_posix(), updated)
        write_beneath(self._root, target.relative_to(self._root).as_posix(), updated.encode("utf-8"))
        return {
            "path": target.relative_to(self._root).as_posix(),
            "lines": len(updated.splitlines()),
        }

    def get_soc_spec(self) -> SoCSpec:
        spec_path = self._root / "spec" / "soc_spec.json"
        if not spec_path.is_file():
            raise FileNotFoundError("spec/soc_spec.json not found in workspace")
        data = json.loads(self.read_file("spec/soc_spec.json", errors="strict"))
        return SoCSpec.model_validate(data)
