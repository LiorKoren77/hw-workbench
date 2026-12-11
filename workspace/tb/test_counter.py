import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

@cocotb.test()
async def test_counter_basic(dut):
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())

    dut.rst_n.value = 0
    dut.en.value = 0
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    assert int(dut.count.value) == 0, "Counter did not reset to 0"

    dut.rst_n.value = 1
    dut.en.value = 1
    for _ in range(5):
        await RisingEdge(dut.clk)

    # One cycle later, count should have incremented
    await RisingEdge(dut.clk)
    assert int(dut.count.value) == 5, f"Expected 5, got {int(dut.count.value)}"
