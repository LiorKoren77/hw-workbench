import asyncio
from collections.abc import AsyncIterator

from app.adapters.base import ToolAdapter
from app.models import Diagnostic, ToolCapability, ToolRunResult


class MockSimAdapter(ToolAdapter):
    tool_id = "mock_sim"
    display_name = "Mock Simulator"
    capability = ToolCapability.SIMULATOR
    enabled_by_default = False  # it runs nothing and always passes

    async def run(
        self, run_id: str, workspace_dir: str, params: dict
    ) -> AsyncIterator[str | ToolRunResult]:
        steps = [
            "[mock-sim] Loading workspace IR...",
            "[mock-sim] Elaborating soc_top (2 clock domains: 100MHz, 200MHz)...",
            "[mock-sim] Running cocotb test_axi_smoke...",
            "[mock-sim] Cycle 120: AXI write 0x4000_0000 = 0xDEADBEEF",
            "[mock-sim] Cycle 145: AXI read  0x4000_0000 -> 0xDEADBEEF (OK)",
            "[mock-sim] Simulation finished.",
        ]
        for line in steps:
            await asyncio.sleep(0.5)
            yield line

        yield ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="passed",
            summary="1/1 smoke tests passed (145 cycles).",
            diagnostics=[
                Diagnostic(severity="info", file="rtl/soc_top.sv", line=42, message="All assertions passed.")
            ],
        )
