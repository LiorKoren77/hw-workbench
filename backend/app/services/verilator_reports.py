import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote

from app.services.tool_jail import cut, read_regular

# The testbench writes the report, so its size, its depth and every text in it can be anything.
MAX_RESULTS_BYTES = 8 * 1024 * 1024
MAX_RESULTS_DEPTH = 50
MAX_FAILURES = 100  # listed; "failed" counts them all
MAX_FAILURE_CHARS = 2000
MAX_TEST_NAME_CHARS = 300
_FEED_BYTES = 64 * 1024


# cocotb's properties of a test: the simulation time at its end. The unit is always ns.
_TIME_PROPERTIES = ("sim_time_unit", "sim_time_stop")
_TIME_RE = re.compile(r"\d{1,15}(\.\d{1,9})?")


def _nanoseconds(test: dict[str, str]) -> str | None:
    """As the report writes it, so nothing is lost: "35.001"."""
    stop = test.get("sim_time_stop", "")
    return stop if test.get("sim_time_unit") == "ns" and _TIME_RE.fullmatch(stop) else None


class _ResultsCounter:
    """Counts the tests of a results.xml while it is parsed (an XMLParser target), so the
    report never becomes a tree in memory, which can take 60 times the size of the file."""

    def __init__(self) -> None:
        self.open: list[str] = []  # tags of the open elements
        self.tests: list[dict[str, str]] = []  # the open <testcase>s, each with what was in it
        self.reading = ""  # the text of the open <failure> or <error> goes to its test
        self.total = self.failed = self.skipped = 0
        self.failures: list[dict] = []

    def start(self, tag: str, attrib: dict[str, str]) -> None:
        if len(self.open) >= MAX_RESULTS_DEPTH:
            raise ValueError("elements nested too deeply")
        self.reading = ""
        if self.open and self.open[-1] == "testcase" and tag in ("failure", "error", "skipped"):
            test = self.tests[-1]
            if tag not in test:  # the first one of each counts
                test[tag] = attrib.get("message", "")
                self.reading = "" if test[tag] else tag
        elif tag == "property" and self.tests and attrib.get("name") in _TIME_PROPERTIES:
            self.tests[-1].setdefault(attrib["name"], attrib.get("value", ""))
        self.open.append(tag)
        if tag == "testcase":
            self.tests.append({"name": attrib.get("name", "unknown")})

    def data(self, text: str) -> None:
        if self.reading and len(self.tests[-1][self.reading]) <= MAX_FAILURE_CHARS:
            self.tests[-1][self.reading] += text[: MAX_FAILURE_CHARS + 1]

    def end(self, tag: str) -> None:
        self.reading = ""
        self.open.pop()
        if tag != "testcase":
            return
        test = self.tests.pop()
        if "skipped" in test:
            self.skipped += 1
            return
        self.total += 1  # without the skipped ones: the tests that actually ran
        # JUnit reports assertion failures as <failure> and unexpected exceptions as <error>.
        message = test.get("failure", test.get("error"))
        if message is not None:
            self.failed += 1
            if self.failed <= MAX_FAILURES:
                self.failures.append({
                    "test": cut(test["name"], MAX_TEST_NAME_CHARS),
                    "message": cut(message.strip(), MAX_FAILURE_CHARS),
                    "ended_at_ns": _nanoseconds(test),
                })

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise ValueError("cocotb writes no document type, and one can define entities")


def parse_cocotb_results(results_xml: Path) -> dict | None:
    """The test counts and failures in cocotb's JUnit results.xml; None without a usable one."""
    counter = _ResultsCounter()
    parser = ET.XMLParser(target=counter)
    try:
        report = read_regular(str(results_xml), MAX_RESULTS_BYTES)
        for i in range(0, len(report), _FEED_BYTES):  # an error stops it only between two feeds
            parser.feed(report[i : i + _FEED_BYTES])
        parser.close()
    except (ValueError, ET.ParseError):
        return None
    return {
        "total": counter.total,
        "passed": counter.total - counter.failed,
        "failed": counter.failed,
        "skipped": counter.skipped,
        "failures": counter.failures,
    }


# coverage.dat is written by the simulation too. The stock design's has 50 KB.
MAX_COVERAGE_BYTES = 16 * 1024 * 1024
MAX_COVERED_LINES = 1_000_000  # over all the line ranges in it
MAX_MISSED = 200  # listed; the totals count them all
MAX_MISSED_DETAIL = 50  # toggles, expressions and cover statements: long lists, less often needed
MAX_POINT_NAME_CHARS = 200

_COVERAGE_RECORD_RE = re.compile(r"C '(.*)' (\d{1,20})")
# Verilator's names for the arms of if and case, and the ones shown. In a chain of else-ifs
# it calls every `if` but the last "elsif". It files a chain's arms and those of a case under
# v_line, the others under v_branch.
_ARMS = {"if": "if", "elsif": "if", "else": "else", "case": "case arm"}


def percent(hit: int, found: int) -> float:
    """Rounded down, so 100.0 means all of them."""
    return hit * 1000 // found / 10 if found else 0.0


def _line_numbers(ranges: str) -> list[range]:
    """The lines of a record's "S" field: "12,14-16"."""
    out = []
    for part in ranges.split(","):
        first, _, last = part.partition("-")
        if len(part) > 19:
            raise ValueError("not line numbers")
        out.append(range(int(first), int(last or first) + 1))
    return out


def parse_coverage(report: str, base: Path, workspace: Path, copy: Path | None = None) -> dict:
    """Line, branch, toggle and expression coverage, and the cover statements reached, from
    Verilator's coverage.dat. Its own LCOV export mixes them: there a line counts as covered
    when a signal declared on it changed, and every bit of a signal is a "branch".

    Each point of the source counts once, and is hit if it is in any instance of its module.
    base is where relative file names start, and what a name in copy, a copy of it, stands for.
    Raises ValueError if the report is too large."""
    counts: dict[tuple, int] = {}  # (kind, file, line, column, name) -> hits
    ranges: dict[tuple, dict[str, int]] = {}  # the lines that run with a point -> hits
    paths: dict[str, str] = {}  # as in the report -> absolute
    skipped = 0
    for record in report.split("\n"):
        if not record or record.startswith("#"):
            continue
        try:
            text, hits = _COVERAGE_RECORD_RE.fullmatch(record).groups()
            fields = dict(f.split("\x02", 1) for f in text.split("\x01")[1:])
            kind = fields["page"].partition("/")[0]
            line, column, name, file = int(fields["l"]), int(fields["n"]), fields["o"], fields["f"]
            if "S" in fields:
                _line_numbers(fields["S"])
        except (AttributeError, KeyError, ValueError):
            skipped += 1
            continue
        if file not in paths:
            path = Path(os.path.normpath(base / unquote(file)))
            if copy is not None and path.is_relative_to(copy):
                path = base / path.relative_to(copy)
            paths[file] = str(path)
        point = (kind, paths[file], line, column, name)
        counts[point] = counts.get(point, 0) + int(hits)
        if "S" in fields:
            per_range = ranges.setdefault(point, {})
            per_range[fields["S"]] = per_range.get(fields["S"], 0) + int(hits)

    def place(path: str, line: int) -> str:
        shown = os.path.relpath(path, workspace) if Path(path).is_relative_to(workspace) else path
        return f"{cut(shown, MAX_POINT_NAME_CHARS)}:{line}"

    lines: dict[tuple[str, int], bool] = {}
    branches: list[tuple] = []
    toggles: dict[tuple, list[int]] = {}  # (file, line, column, signal) -> [bits, bits that changed]
    others: dict[str, list[tuple]] = {"v_expr": [], "v_user": []}
    budget = MAX_COVERED_LINES
    for point in sorted(counts, key=lambda p: (p[1], p[2], p[3], p[4])):
        kind, file, line, column, name = point
        hit = counts[point] > 0
        if kind in ("v_line", "v_branch"):
            ran: dict[int, bool] = {}
            for text, hits in ranges.get(point, {}).items():
                for numbers in _line_numbers(text):
                    budget -= len(numbers)
                    if budget < 0:
                        raise ValueError(f"more than {MAX_COVERED_LINES} lines")
                    for n in numbers:
                        ran[n] = ran.get(n, False) or hits > 0
            for n, did in ran.items():  # a line is covered if all the code on it ran
                lines[file, n] = lines.get((file, n), True) and did
            if kind == "v_branch" or name in _ARMS:
                branches.append((file, line, f"({_ARMS.get(name, name)})", hit))
        elif kind == "v_toggle":
            bits = toggles.setdefault((file, line, column, re.split(r"[\[:]", name, maxsplit=1)[0]), [0, 0])
            bits[0] += 1
            bits[1] += hit
        elif kind in others:
            others[kind].append((file, line, name, hit))
        else:
            skipped += 1

    def missed(points: list[tuple]) -> list[str]:
        return [f"{place(f, n)} {cut(unquote(name), MAX_POINT_NAME_CHARS)}"
                for f, n, name, hit in points if not hit]

    def detail(found: int, hit: int, listed: list[str]) -> dict:
        return {"found": found, "hit": hit, "pct": percent(hit, found),
                "missed": listed[:MAX_MISSED_DETAIL], "missed_total": len(listed)}

    uncovered = [place(f, n) for (f, n), hit in sorted(lines.items()) if not hit]
    lines_hit = len(lines) - len(uncovered)
    untaken = missed(branches)
    untoggled = [(f, n, f"{signal} ({bits - hit}/{bits} bits)", bits == hit)
                 for (f, n, _, signal), (bits, hit) in toggles.items()]
    exprs, covers = missed(others["v_expr"]), missed(others["v_user"])
    return {
        "lines_found": len(lines),
        "lines_hit": lines_hit,
        "line_pct": percent(lines_hit, len(lines)),
        "uncovered": uncovered[:MAX_MISSED],
        "uncovered_total": len(uncovered),
        "branches_found": len(branches),
        "branches_hit": len(branches) - len(untaken),
        "branch_pct": percent(len(branches) - len(untaken), len(branches)),
        "uncovered_branches": untaken[:MAX_MISSED],
        "uncovered_branches_total": len(untaken),
        "toggle": detail(sum(b for b, _ in toggles.values()), sum(h for _, h in toggles.values()),
                         missed(untoggled)),
        "expression": detail(len(others["v_expr"]), len(others["v_expr"]) - len(exprs), exprs),
        "cover_statements": detail(len(others["v_user"]), len(others["v_user"]) - len(covers), covers),
        "skipped_records": skipped,
    }


def read_coverage(
    dat: Path | None, tb_dir: Path, workspace: Path, copy: Path | None = None
) -> tuple[dict | None, list[str]]:
    """The coverage in dat, which a simulation in tb_dir or in a copy of it wrote, and log lines
    about it."""
    if dat is None:
        return None, ["", ("[coverage] No coverage: the simulation wrote no coverage.dat. The testbench's "
                           "Makefile must give Verilator --coverage when RTL_COVERAGE is 1.")]
    try:
        report = read_regular(str(dat), MAX_COVERAGE_BYTES).decode("utf-8", errors="replace")
        cov = parse_coverage(report, tb_dir, workspace, copy)
    except ValueError as exc:
        return None, ["", f"[coverage] No coverage: coverage.dat cannot be used ({exc})."]

    toggle, expression, covers = cov["toggle"], cov["expression"], cov["cover_statements"]
    if not any((cov["lines_found"], cov["branches_found"], toggle["found"], expression["found"], covers["found"])):
        return None, ["", "[coverage] No coverage: coverage.dat has no point of the design that can be counted."]
    logs = [""]
    for what, unit, pct, hit, found, listed in (
        ("Line", "lines of code run", cov["line_pct"], cov["lines_hit"], cov["lines_found"], cov["uncovered"]),
        ("Branch", "arms of if, else and case taken", cov["branch_pct"], cov["branches_hit"],
         cov["branches_found"], cov["uncovered_branches"]),
        ("Toggle", "signal bits changed", toggle["pct"], toggle["hit"], toggle["found"], toggle["missed"]),
        ("Expression", "ways to decide a condition seen", expression["pct"], expression["hit"],
         expression["found"], expression["missed"]),
        ("Cover statement", "reached", covers["pct"], covers["hit"], covers["found"], covers["missed"]),
    ):
        if found:
            logs.append(f"[coverage] {what} coverage: {pct:.1f}% ({hit}/{found} {unit})")
            if listed:
                logs.append(f"[coverage]   missed: {', '.join(listed[:10])}" + (", ..." if len(listed) > 10 else ""))
    if cov["skipped_records"]:
        logs.append(f"[coverage] {cov['skipped_records']} record(s) of coverage.dat were not understood "
                    "and are not counted.")
    return cov, logs
