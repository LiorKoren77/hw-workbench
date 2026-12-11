import asyncio
import xml.etree.ElementTree as ET
from pathlib import Path


def parse_cocotb_results(results_xml: Path) -> dict | None:
    """Parses cocotb's JUnit results.xml into structured test counts and failures."""
    if not results_xml.is_file():
        return None

    tree = ET.parse(results_xml)
    root = tree.getroot()
    testcases = list(root.iter("testcase"))

    failures: list[dict[str, str]] = []
    for tc in testcases:
        fail = tc.find("failure")
        if fail is not None:
            failures.append(
                {
                    "test": tc.attrib.get("name", "unknown"),
                    "message": (fail.attrib.get("message") or fail.text or "").strip(),
                }
            )

    total = len(testcases)
    failed = len(failures)
    return {
        "total": total,
        "passed": total - failed,
        "failed": failed,
        "failures": failures,
    }


async def collect_verilator_coverage(tb_dir: Path) -> tuple[dict | None, list[str]]:
    """Converts coverage.dat to LCOV info and returns coverage stats + log lines."""
    cov_dat = next(tb_dir.rglob("coverage.dat"), None)
    if cov_dat is None:
        return None, []

    info_path = tb_dir / "coverage.info"
    proc = await asyncio.create_subprocess_exec(
        "verilator_coverage",
        "--write-info",
        str(info_path),
        str(cov_dat),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    await proc.wait()

    if proc.returncode != 0 or not info_path.is_file():
        return None, ["[coverage] Failed to run verilator_coverage."]

    stats = _parse_lcov_info(info_path)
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
    return stats, logs


_MAX_REPORTED = 200


def _parse_lcov_info(info_path: Path) -> dict:
    current_file = ""
    lines_found = 0
    lines_hit = 0
    uncovered: list[str] = []
    branches_found = 0
    branches_hit = 0
    uncovered_branches: list[str] = []
    seen_branch_lines: set[str] = set()

    for line in info_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("SF:"):
            current_file = Path(line[3:]).name
        elif line.startswith("DA:"):
            parts = line[3:].split(",")
            if len(parts) >= 2:
                line_no, hits = parts[0], int(parts[1])
                lines_found += 1
                if hits > 0:
                    lines_hit += 1
                else:
                    uncovered.append(f"{current_file}:{line_no}")
        elif line.startswith("BRDA:"):
            # BRDA:<line>,<block>,<branch>,<taken>; <taken> is an int or "-" (not executed).
            parts = line[5:].split(",")
            if len(parts) >= 4:
                line_no, taken_str = parts[0], parts[3].strip()
                taken = 0 if taken_str == "-" else int(taken_str)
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
    }
