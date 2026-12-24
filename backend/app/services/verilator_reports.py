import asyncio
import xml.etree.ElementTree as ET
from pathlib import Path

from app.services.sandbox import spawn_contained
from app.services.tool_jail import cut, read_regular

# The testbench writes the report, so its size, its depth and every text in it can be anything.
MAX_RESULTS_BYTES = 8 * 1024 * 1024
MAX_RESULTS_DEPTH = 50
MAX_FAILURES = 100  # listed; "failed" counts them all
MAX_FAILURE_CHARS = 2000
MAX_TEST_NAME_CHARS = 300
_FEED_BYTES = 64 * 1024


class _ResultsCounter:
    """Counts the tests of a results.xml while it is parsed (an XMLParser target), so the
    report never becomes a tree in memory, which can take 60 times the size of the file."""

    def __init__(self) -> None:
        self.open: list[str] = []  # tags of the open elements
        self.tests: list[dict[str, str]] = []  # the open <testcase>s, each with what was in it
        self.reading = ""  # the text of the open <failure> or <error> goes to its test
        self.total = self.failed = self.skipped = 0
        self.failures: list[dict[str, str]] = []

    def start(self, tag: str, attrib: dict[str, str]) -> None:
        if len(self.open) >= MAX_RESULTS_DEPTH:
            raise ValueError("elements nested too deeply")
        self.reading = ""
        if self.open and self.open[-1] == "testcase" and tag in ("failure", "error", "skipped"):
            test = self.tests[-1]
            if tag not in test:  # the first one of each counts
                test[tag] = attrib.get("message", "")
                self.reading = "" if test[tag] else tag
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


async def collect_verilator_coverage(tb_dir: Path) -> tuple[dict | None, list[str]]:
    """Converts coverage.dat to LCOV info and returns coverage stats + log lines."""
    cov_dat = next(tb_dir.rglob("coverage.dat"), None)
    if cov_dat is None:
        return None, []

    info_path = tb_dir / "coverage.info"
    # Same containment as the simulation: stripped env, killed with the run.
    proc = await spawn_contained(
        ["verilator_coverage", "--write-info", str(info_path), str(cov_dat)],
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    await proc.wait()

    if proc.returncode != 0 or not info_path.is_file():
        return None, ["[coverage] Failed to run verilator_coverage."]

    stats = await asyncio.to_thread(_parse_lcov_info, info_path)
    logs = [
        "",
        (
            f"[coverage] Line coverage: {stats['line_pct']:.1f}% "
            f"({stats['lines_hit']}/{stats['lines_found']} lines)"
        ),
    ]
    logs.append(
        f"[coverage] Branch coverage: {stats['branch_pct']:.1f}% "
        f"({stats['branches_hit']}/{stats['branches_found']} branch points)"
    )
    if stats["uncovered"]:
        logs.append(f"[coverage] Uncovered lines: {', '.join(stats['uncovered'][:10])}")
    if stats["uncovered_branches"]:
        logs.append(
            "[coverage] Partially covered branches: "
            f"{', '.join(stats['uncovered_branches'][:10])}"
        )
    if stats.get("malformed_lines"):
        logs.append(
            f"[coverage] Skipped {stats['malformed_lines']} malformed line(s) in coverage.info; "
            "coverage numbers may be incomplete."
        )
    return stats, logs


_MAX_REPORTED = 200


def _parse_lcov_info(info_path: Path) -> dict:
    """Parse lcov info; malformed DA/BRDA lines are skipped and counted, never raised."""
    current_file = ""
    lines_found = 0
    lines_hit = 0
    uncovered: list[str] = []
    branches_found = 0
    branches_hit = 0
    uncovered_branches: list[str] = []
    seen_branch_lines: set[str] = set()
    malformed = 0

    try:
        text = info_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    for line in text.splitlines():
        if line.startswith("SF:"):
            current_file = Path(line[3:]).name
        elif line.startswith("DA:"):
            parts = line[3:].split(",")
            try:
                line_no, hits = str(int(parts[0])), int(parts[1])
            except (ValueError, IndexError):
                malformed += 1
                continue
            lines_found += 1
            if hits > 0:
                lines_hit += 1
            else:
                uncovered.append(f"{current_file}:{line_no}")
        elif line.startswith("BRDA:"):
            # BRDA:<line>,<block>,<branch>,<taken>; <taken> is an int or "-" (not executed).
            parts = line[5:].split(",")
            try:
                line_no = str(int(parts[0]))
                taken_str = parts[3].strip()
                taken = 0 if taken_str == "-" else int(taken_str)
            except (ValueError, IndexError):
                malformed += 1
                continue
            branches_found += 1
            if taken > 0:
                branches_hit += 1
            else:
                key = f"{current_file}:{line_no}"
                if key not in seen_branch_lines:
                    seen_branch_lines.add(key)
                    uncovered_branches.append(key)

    pct = (lines_hit / lines_found * 100.0) if lines_found > 0 else 0.0
    branch_pct = (branches_hit / branches_found * 100.0) if branches_found > 0 else 0.0
    return {
        "lines_found": lines_found,
        "lines_hit": lines_hit,
        "line_pct": round(pct, 2),
        "uncovered": uncovered[:_MAX_REPORTED],
        "uncovered_total": len(uncovered),
        "branches_found": branches_found,
        "branches_hit": branches_hit,
        "branch_pct": round(branch_pct, 2),
        "uncovered_branches": uncovered_branches[:_MAX_REPORTED],
        "uncovered_branches_total": len(uncovered_branches),
        "malformed_lines": malformed,
    }
