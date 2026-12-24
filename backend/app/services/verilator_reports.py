import asyncio
import xml.etree.ElementTree as ET
from pathlib import Path

from app.services.sandbox import spawn_contained

# A test chooses the length of its failure message, and the whole file is parsed in memory.
MAX_RESULTS_BYTES = 8 * 1024 * 1024
MAX_FAILURES = 100  # listed; "failed" counts them all
MAX_FAILURE_CHARS = 2000


def parse_cocotb_results(results_xml: Path) -> dict | None:
    """Parses cocotb's JUnit results.xml into structured test counts and failures."""
    if not results_xml.is_file() or results_xml.stat().st_size > MAX_RESULTS_BYTES:
        return None

    try:
        root = ET.parse(results_xml).getroot()
    except ET.ParseError:
        return None
    testcases = list(root.iter("testcase"))

    failures: list[dict[str, str]] = []
    failed = 0
    skipped = 0
    for tc in testcases:
        if tc.find("skipped") is not None:
            skipped += 1
            continue
        # JUnit reports assertion failures as <failure> and unexpected exceptions as <error>.
        fail = tc.find("failure")
        if fail is None:
            fail = tc.find("error")
        if fail is not None:
            failed += 1
            message = (fail.attrib.get("message") or fail.text or "").strip()
            if len(message) > MAX_FAILURE_CHARS:
                message = message[:MAX_FAILURE_CHARS] + " [cut]"
            if failed <= MAX_FAILURES:
                failures.append({"test": tc.attrib.get("name", "unknown"), "message": message})

    # "total" excludes skipped tests so it means "tests that actually ran".
    total = len(testcases) - skipped
    return {
        "total": total,
        "passed": total - failed,
        "failed": failed,
        "skipped": skipped,
        "failures": failures,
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
