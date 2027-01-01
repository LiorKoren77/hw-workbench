"""Runs in the Dockerfile: simulates the demo design once, as the page's Run button does, so that
ccache has its compiled code. Without that a visitor's first simulation after each deploy takes
minutes on the small VM. The image is not built if a test of the demo fails."""

import asyncio
import shutil
import sys
from pathlib import Path

sys.path.insert(0, "/app/backend")
from app.adapters.verilator_sim import VerilatorSimAdapter
from app.models import ToolRunResult

# Not a copy: with coverage, the compiled code has the paths of the design's files in it.
WORKSPACE = Path("/app/workspace")


async def main() -> int:
    before = set(WORKSPACE.rglob("*"))
    result = None
    async for item in VerilatorSimAdapter().run("demo", str(WORKSPACE), {}):
        if isinstance(item, ToolRunResult):
            result = item
        else:
            print(item)
    for made in sorted(set(WORKSPACE.rglob("*")) - before):  # a directory comes before what is in it
        if made.is_dir():
            shutil.rmtree(made)
        else:
            made.unlink(missing_ok=True)
    print(result.summary if result else "no result")
    return 0 if result and result.status == "passed" else 1


sys.exit(asyncio.run(main()))
