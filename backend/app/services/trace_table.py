"""Reads a waveform in a process of its own. A design and its testbench can write one of any size
and with anything in it, so it is not opened in the server: ``waveform_slicer`` runs under
Landlock with the trace as its only input, no network, a memory cap, a timeout and capped
output, and prints the table."""

import asyncio
import contextlib
import os
import shutil
import sys
import time
from pathlib import Path

from app.services import landlock_exec, waveform_slicer
from app.services.sandbox import (
    SandboxError,
    kill_process_group,
    spawn_contained,
    to_the_end,
    tool_env,
    without_network,
)
from app.services.tool_jail import CappedOutput, jailed

MEMORY_CAP_BYTES = 512 * 1024 * 1024
TIMEOUT_S = 30.0
MAX_TABLE_LINES = 40
MAX_TABLE_CHARS = 4000


async def trace_table(kind: str, trace: Path, args: list[str]) -> tuple[str | None, str | None]:
    """(the table, or why there is none). kind and args are those of waveform_slicer's command
    line. trace is a regular file that nothing changes any more: what wrote it is gone."""
    slicer = Path(waveform_slicer.__file__).resolve()
    ro = [Path("/usr"), Path(sys.prefix), slicer, trace]
    ro += [p for p in (Path("/etc/ld.so.cache"),) if p.exists()]
    env = {k: v for k, v in tool_env().items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    if (prlimit := shutil.which("prlimit")) is None:
        return None, "Executable not found: prlimit"
    cmd = [prlimit, f"--as={MEMORY_CAP_BYTES}", "--", sys.executable, "-I", "-B", str(slicer), kind, str(trace), *args]
    try:
        proc = await spawn_contained(
            without_network(jailed(cmd, ro, [Path(os.devnull)])),
            cwd=str(trace.parent), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
    except (FileNotFoundError, SandboxError) as exc:
        return None, str(exc)
    out = CappedOutput(MAX_TABLE_LINES, MAX_TABLE_CHARS)
    lines: list[str] = []
    deadline = time.monotonic() + TIMEOUT_S
    try:
        assert proc.stdout is not None
        async with contextlib.aclosing(out.stream(proc.stdout, deadline)) as stream:
            async for line in stream:
                lines.append(line)
        if not out.timed_out:
            try:
                await asyncio.wait_for(proc.wait(), max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                out.timed_out = True
    finally:
        await to_the_end(kill_process_group(proc))
    if out.timed_out:
        return None, f"reading the trace took longer than {TIMEOUT_S:g} s"
    if proc.returncode != 0:
        why = next((ln for ln in lines if ln.strip()), f"exit code {proc.returncode}")
        if proc.returncode == landlock_exec.LANDLOCK_UNAVAILABLE:
            why = "this kernel has no Landlock"
        return None, why[:500]
    if out.dropped:
        lines.append(f"({out.dropped} more line(s) not shown)")
    return "\n".join(lines), None
