"""Which .bs files each rtl_gen/<module>.v was compiled from, and whether they have changed.

bsc_compile writes ``rtl_gen/.sources.json`` with the Verilog: per compile the top file, a
hash of every .bs file it read (the top file and what it imports) and a hash of every .v
file it wrote. The tools that read rtl_gen/ compare: editing a .bs file without compiling
it, or with a compile that fails, leaves the old Verilog there, and a PASS on that says
nothing about the source. File times are not used (a checkout or a copy changes them).

The write policy keeps the agent from writing the record (a hidden file).
"""

import hashlib
import logging
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, TypeAdapter

from app.models import Diagnostic, ToolRunResult
from app.services.tool_jail import read_beneath, write_beneath

logger = logging.getLogger(__name__)

GEN_DIR = "rtl_gen"
RECORD = ".sources.json"
MAX_RECORD_BYTES = 4 * 1024 * 1024
MAX_FILE_BYTES = 8 * 1024 * 1024  # more than bsc_compile reads or publishes
_SHOWN = 4  # files named in a message; the rest are counted

ALLOW_OUTDATED = (
    "Run even if a file in rtl_gen/ is out of date: its .bs source has changed since "
    "bsc_compile wrote it. The result then says so."
)


class Compile(BaseModel):
    file: str  # the .bs file bsc_compile was given
    sources: dict[str, str]  # each .bs file it read -> hash
    modules: dict[str, str]  # each module it wrote -> hash of its .v file


_RECORD = TypeAdapter(list[Compile])

# Of a .bs file: its names and strings, and what may hold one without using it.
_BH_LEX = re.compile(r"""
      (?P<string> "(?:[^"\\\n]|\\.)*" )
    | (?P<skip> '(?:\\.[^\n']*|[^'\\\n])'           # a character
              | (?<![-!#$%&*+./<=>?@\\^|~:])        # a comment to the end of the line, unless
                --+(?![-!#$%&*+./<=>?@\\^|~:])[^\n]* )  # the dashes belong to an operator
    | (?P<comment> \{-(?!\#) )
    | (?P<name> [A-Za-z_][A-Za-z0-9_']* )
""", re.VERBOSE)
_BH_NESTED = re.compile(r"\{-|-\}")


def _load(root: Path) -> list[Compile]:
    """The record; empty if there is none or it cannot be used."""
    if not os.path.lexists(root / GEN_DIR / RECORD):
        return []
    try:
        return _RECORD.validate_json(read_beneath(root, f"{GEN_DIR}/{RECORD}", MAX_RECORD_BYTES))
    except (ValueError, OSError) as exc:  # pydantic's ValidationError is a ValueError
        logger.warning("%s/%s cannot be used: %s", GEN_DIR, RECORD, str(exc)[:300])
        return []


def _digest_of(root: Path, rel: str) -> str:
    """A hash of the file; empty if it is not there or cannot be read."""
    try:
        data = read_beneath(root, rel, MAX_FILE_BYTES)
    except (ValueError, OSError):
        return ""
    if rel.endswith(".bs"):  # as bsc_compile gives it to bsc
        data = data.decode("utf-8", errors="replace").encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def record(root: Path, file: str, staged: Path, packages: set[str], modules: list[str]) -> tuple[list[str], list[str]]:
    """Writes down a compile of file that succeeded: staged has the .bs files as bsc got
    them, packages are the ones it compiled and modules the ones now in rtl_gen/.

    A module that an earlier compile of the same file made, that is out of date and that no
    source names any more is removed: every simulation would still build it, and nobody could
    compile it again. Returns (the files removed, the others that are out of date)."""
    at = Path(file).parent
    packages = packages | {Path(file).stem}
    compiles = _load(root)
    for c in compiles:
        c.modules = {m: d for m, d in c.modules.items() if m not in modules}
    earlier = [f"{GEN_DIR}/{m}.v" for c in compiles if c.file == file for m in c.modules]
    left = list(check(root, earlier).outdated)
    gone = {Path(name).stem for name in left}
    for source in sorted(staged.glob("*.bs")) if gone else []:
        gone -= _names(source.read_text(encoding="utf-8"))
    removed = [name for name in left if Path(name).stem in gone]
    for name in removed:
        (root / name).unlink()
    for c in compiles:
        c.modules = {m: d for m, d in c.modules.items() if m not in gone}
    compiles.append(Compile(
        file=file,
        sources={(at / f"{p}.bs").as_posix(): _digest_of(staged, f"{p}.bs") for p in sorted(packages)},
        modules={m: _digest_of(root, f"{GEN_DIR}/{m}.v") for m in modules},
    ))
    compiles = [c for c in compiles if c.modules]
    if compiles or removed:
        write_beneath(root, f"{GEN_DIR}/{RECORD}", _RECORD.dump_json(compiles, indent=1))
    return removed, [name for name in left if name not in removed]


def _tokens(source: str, kind: str) -> Iterator[re.Match[str]]:
    """The names ("name", also those in pragmas) or strings ("string") of a .bs file, without
    its comments."""
    pos = 0
    while m := _BH_LEX.search(source, pos):
        pos = m.end()
        if m.lastgroup == kind:
            yield m
        elif m.lastgroup == "comment":
            depth = 1
            while depth and (c := _BH_NESTED.search(source, pos)):
                depth += 1 if c.group() == "{-" else -1
                pos = c.end()
            if depth:
                break


def _names(source: str) -> set[str]:
    return {m.group() for m in _tokens(source, "name")}


def strings_bsc_cannot_write(source: str) -> list[tuple[int, str]]:
    """(line, character) for each string of a .bs file with a character above U+00FF. bsc ends
    with an internal error when such a string gets into the Verilog, and does not say where."""
    return [(source.count("\n", 0, m.start()) + 1, wide)
            for m in _tokens(source, "string") if (wide := next((c for c in m.group() if ord(c) > 0xFF), ""))]


@dataclass
class Freshness:
    """What is known about the files of rtl_gen/ that a run reads."""

    outdated: dict[str, str] = field(default_factory=dict)  # file -> why
    recompile: list[str] = field(default_factory=list)  # the .bs files to compile for them
    orphans: list[str] = field(default_factory=list)  # those of them whose .bs file is gone
    unknown: list[str] = field(default_factory=list)  # not in the record as they are now

    def refusal(self) -> str:
        """Why the run is not made; empty if nothing is out of date."""
        if not self.outdated:
            return ""
        return (f"Not run: {self._why()}. {self._remedy()} To run on the old Verilog anyway, the user "
                "can set allow_outdated in this tool's params.")

    def _remedy(self) -> str:
        return " ".join(s for s in (
            f"Run bsc_compile first (file: {_some(self.recompile)})." if self.recompile else "",
            f"Put the .bs file back, or delete {_some(self.orphans)} if nothing uses it any more."
            if self.orphans else "") if s)

    def outdated_note(self) -> str:
        if not self.outdated:
            return ""
        return f"WARNING: {self._why()}. {self._remedy()}"

    def notes(self) -> list[str]:
        """What the user should know, if the run is made."""
        return [n for n in (self.outdated_note(), self._unknown_note()) if n]

    def mark(self, result: ToolRunResult) -> ToolRunResult:
        """The result, saying which of the Verilog it is about does not match its source."""
        summary, diagnostics = result.summary, list(result.diagnostics)
        if self.outdated:
            summary = f"ON OUT-OF-DATE VERILOG ({self._why()}): {summary}"
            diagnostics += self.warnings()
        if note := self._unknown_note():
            summary = f"{summary} {note}"
        return result.model_copy(update={
            "summary": summary, "diagnostics": diagnostics,
            "metadata": {**result.metadata, "outdated": list(self.outdated)}})

    def warnings(self, severity: str = "warning") -> list[Diagnostic]:
        return [Diagnostic(severity=severity, file=f, message=f"Out of date: {why} since bsc_compile wrote it.")
                for f, why in list(self.outdated.items())[:50]]

    def _why(self) -> str:
        return _some([f"{f} is out of date ({why})" for f, why in self.outdated.items()])

    def _unknown_note(self) -> str:
        if not self.unknown:
            return ""
        return (f"Note: not compared with a .bs source: {_some(self.unknown)} (no record that bsc_compile "
                "wrote it as it is now; compile again to get one).")


def _some(names: list[str]) -> str:
    more = f" and {len(names) - _SHOWN} more" if len(names) > _SHOWN else ""
    return ", ".join(names[:_SHOWN]) + more


def check(root: Path, files: Iterable[str]) -> Freshness:
    """Compares the files of rtl_gen/ among files (workspace paths) with the sources they
    were compiled from, as both are now."""
    found = Freshness()
    names = [f for f in dict.fromkeys(files) if Path(f).parent.as_posix() == GEN_DIR]
    if not names:
        return found
    compiles = _load(root)
    changed: dict[str, str] = {}  # .bs file and hash -> what happened to it, or ""

    def change(source: str, was: str) -> str:
        key = f"{was} {source}"
        if key not in changed:
            now = _digest_of(root, source)
            changed[key] = "" if now == was else f"{source} has changed" if now else f"{source} is gone"
        return changed[key]

    for name in names:
        module = Path(name).stem
        made_by = next((c for c in compiles if module in c.modules), None)
        if made_by is None or _digest_of(root, name) != made_by.modules[module]:
            found.unknown.append(name)  # also one changed by hand
            continue
        if why := [w for source, was in made_by.sources.items() if (w := change(source, was))]:
            found.outdated[name] = _some(why)
            if not _digest_of(root, made_by.file):
                found.orphans.append(name)
            elif made_by.file not in found.recompile:
                found.recompile.append(made_by.file)
    return found
