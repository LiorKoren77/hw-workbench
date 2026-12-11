import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer


@cocotb.test()
async def test_soc_reset_and_status(dut):
    """Verify reset holds status_ok low and release brings it high."""
    cocotb.start_soon(Clock(dut.clk_sys, 10, units="ns").start())

    dut.rst_n.value = 0
    await RisingEdge(dut.clk_sys)
    await RisingEdge(dut.clk_sys)
    assert int(dut.status_ok.value) == 0, "Expected status_ok == 0 while in reset"

    dut.rst_n.value = 1
    await RisingEdge(dut.clk_sys)
    assert int(dut.status_ok.value) == 1, "Expected status_ok == 1 after reset release"


@cocotb.test()
async def test_soc_axi_activity(dut):
    """Run the SoC for 20 cycles after reset to exercise cpu_stub -> ram_stub."""
    cocotb.start_soon(Clock(dut.clk_sys, 10, units="ns").start())

    dut.rst_n.value = 0
    for _ in range(3):
        await RisingEdge(dut.clk_sys)

    dut.rst_n.value = 1
    for _ in range(20):
        await RisingEdge(dut.clk_sys)

    assert int(dut.status_ok.value) == 1, "status_ok dropped unexpectedly"


def _check_cpu_bus_reset(dut, tag):
    """While rst_n is low, CPU master valids and address/data must be at reset values."""
    for sig in ("cpu_to_ram_awvalid", "cpu_to_ram_wvalid", "cpu_to_ram_arvalid"):
        assert int(getattr(dut, sig).value) == 0, f"{tag}: {sig} asserted"
    for sig in ("cpu_to_ram_awaddr", "cpu_to_ram_araddr", "cpu_to_ram_wdata"):
        assert int(getattr(dut, sig).value) == 0, f"{tag}: {sig} non-zero"


@cocotb.test()
async def test_soc_reset_stress(dut):
    """Repeated reset pulses of varying length, including a sub-cycle async
    reset glitch, must keep status_ok tracking rst_n and keep the CPU bus idle."""
    cocotb.start_soon(Clock(dut.clk_sys, 10, unit="ns").start())

    # Initial reset, released, then run a few cycles.
    dut.rst_n.value = 0
    await RisingEdge(dut.clk_sys)
    _check_cpu_bus_reset(dut, "initial reset")
    dut.rst_n.value = 1
    for _ in range(5):
        await RisingEdge(dut.clk_sys)
    assert int(dut.status_ok.value) == 1, "status_ok low after first release"

    # Sub-cycle asynchronous reset glitch between clock edges.
    await Timer(2, unit="ns")
    dut.rst_n.value = 0
    await Timer(1, unit="ns")
    assert int(dut.status_ok.value) == 0, "status_ok did not follow async reset assert"
    dut.rst_n.value = 1
    await Timer(1, unit="ns")
    assert int(dut.status_ok.value) == 1, "status_ok did not follow async reset release"
    await RisingEdge(dut.clk_sys)

    # Long reset hold, then several short mid-run pulses.
    dut.rst_n.value = 0
    for _ in range(10):
        await RisingEdge(dut.clk_sys)
        assert int(dut.status_ok.value) == 0, "status_ok high during long reset"
    _check_cpu_bus_reset(dut, "long reset hold")
    dut.rst_n.value = 1
    await RisingEdge(dut.clk_sys)
    assert int(dut.status_ok.value) == 1, "status_ok low after long reset release"

    for width in (1, 2, 3):
        dut.rst_n.value = 0
        await Timer(1, unit="ns")
        _check_cpu_bus_reset(dut, f"{width}-cycle pulse (async clear)")
        for _ in range(width):
            await RisingEdge(dut.clk_sys)
        dut.rst_n.value = 1
        for _ in range(2):
            await RisingEdge(dut.clk_sys)
        assert int(dut.status_ok.value) == 1, f"status_ok low after {width}-cycle pulse"


def _expected_addr(idx):
    return idx * 4


def _expected_wdata(idx):
    return 0xC0DE_0000 | idx


@cocotb.test()
async def test_cpu_axi_write_read_sequence(dut):
    """Protocol-check the CPU master's AXI4-lite traffic to the RAM over four
    write-then-read transactions: addresses/data, valid/payload stability until
    ready, B/R only after their requests, and strict write-before-read ordering."""
    cocotb.start_soon(Clock(dut.clk_sys, 10, unit="ns").start())

    dut.rst_n.value = 0
    for _ in range(2):
        await RisingEdge(dut.clk_sys)
    dut.rst_n.value = 1

    num_txns = 4
    writes_done = reads_done = 0
    aw_done = w_done = ar_done = False
    stalled = {"aw": None, "w": None, "ar": None}

    for cyc in range(300):
        await RisingEdge(dut.clk_sys)  # sample pre-edge values
        awv = int(dut.cpu_to_ram_awvalid.value)
        awr = int(dut.cpu_to_ram_awready.value)
        awa = int(dut.cpu_to_ram_awaddr.value)
        wv = int(dut.cpu_to_ram_wvalid.value)
        wr = int(dut.cpu_to_ram_wready.value)
        wd = int(dut.cpu_to_ram_wdata.value)
        bv = int(dut.cpu_to_ram_bvalid.value)
        bresp = int(dut.cpu_to_ram_bresp.value)
        arv = int(dut.cpu_to_ram_arvalid.value)
        arr = int(dut.cpu_to_ram_arready.value)
        ara = int(dut.cpu_to_ram_araddr.value)
        rv = int(dut.cpu_to_ram_rvalid.value)
        rresp = int(dut.cpu_to_ram_rresp.value)
        rdata = int(dut.cpu_to_ram_rdata.value)

        # Valid and payload must hold until the matching ready is seen.
        for ch, valid, ready, payload in (
            ("aw", awv, awr, awa), ("w", wv, wr, wd), ("ar", arv, arr, ara)
        ):
            if stalled[ch] is not None:
                assert valid and payload == stalled[ch], (
                    f"{ch} valid/payload changed before ready (cycle {cyc})")
            stalled[ch] = payload if (valid and not ready) else None

        # Responses must follow their request handshakes (checked before
        # this edge's handshakes are recorded).
        if bv:
            assert aw_done and w_done, f"B asserted before AW/W handshakes (cycle {cyc})"
            assert bresp == 0, f"bresp={bresp} (expected OKAY) (cycle {cyc})"
            aw_done = w_done = False
            writes_done += 1
        if rv:
            assert ar_done, f"R asserted before AR handshake (cycle {cyc})"
            assert rresp == 0, f"rresp={rresp} (expected OKAY) (cycle {cyc})"
            assert rdata == 0xDEAD_BEEF, f"rdata=0x{rdata:08x} (cycle {cyc})"
            ar_done = False
            reads_done += 1

        # Request handshakes.
        if awv and awr:
            assert writes_done == reads_done, f"AW issued while a read is outstanding (cycle {cyc})"
            assert awa == _expected_addr(writes_done), f"awaddr=0x{awa:08x} (cycle {cyc})"
            aw_done = True
        if wv and wr:
            assert wd == _expected_wdata(writes_done), f"wdata=0x{wd:08x} (cycle {cyc})"
            w_done = True
        if arv and arr:
            assert writes_done == reads_done + 1, f"AR issued before write response (cycle {cyc})"
            assert ara == _expected_addr(reads_done), f"araddr=0x{ara:08x} (cycle {cyc})"
            ar_done = True

        if reads_done == num_txns:
            break

    assert writes_done == num_txns and reads_done == num_txns, (
        f"expected {num_txns} write/read pairs, got writes={writes_done} reads={reads_done}")
    assert int(dut.status_ok.value) == 1, "status_ok dropped during traffic"


def _wrap_addr(idx):
    return (idx & 0xFF) * 4


def _wrap_wdata(idx):
    return 0xC0DE_0000 | (idx & 0xFF)


@cocotb.test()
async def test_cpu_axi_txn_counter_wrap(dut):
    """Run 260 write/read pairs so the 8-bit transaction counter wraps past 255
    back to 0. Checks address, write data, read data, and OKAY responses on every
    handshake, and exercises the upper counter/address/data bits."""
    cocotb.start_soon(Clock(dut.clk_sys, 10, unit="ns").start())

    dut.rst_n.value = 0
    for _ in range(2):
        await RisingEdge(dut.clk_sys)
    dut.rst_n.value = 1

    num_txns = 260
    writes_done = reads_done = 0
    aw_done = w_done = ar_done = False
    stalled = {"aw": None, "w": None, "ar": None}

    for cyc in range(4000):
        await RisingEdge(dut.clk_sys)  # sample pre-edge values
        awv = int(dut.cpu_to_ram_awvalid.value)
        awr = int(dut.cpu_to_ram_awready.value)
        awa = int(dut.cpu_to_ram_awaddr.value)
        wv = int(dut.cpu_to_ram_wvalid.value)
        wr = int(dut.cpu_to_ram_wready.value)
        wd = int(dut.cpu_to_ram_wdata.value)
        bv = int(dut.cpu_to_ram_bvalid.value)
        bresp = int(dut.cpu_to_ram_bresp.value)
        arv = int(dut.cpu_to_ram_arvalid.value)
        arr = int(dut.cpu_to_ram_arready.value)
        ara = int(dut.cpu_to_ram_araddr.value)
        rv = int(dut.cpu_to_ram_rvalid.value)
        rresp = int(dut.cpu_to_ram_rresp.value)
        rdata = int(dut.cpu_to_ram_rdata.value)

        for ch, valid, ready, payload in (
            ("aw", awv, awr, awa), ("w", wv, wr, wd), ("ar", arv, arr, ara)
        ):
            if stalled[ch] is not None:
                assert valid and payload == stalled[ch], (
                    f"{ch} valid/payload changed before ready (cycle {cyc})")
            stalled[ch] = payload if (valid and not ready) else None

        if bv:
            assert aw_done and w_done, f"B asserted before AW/W handshakes (cycle {cyc})"
            assert bresp == 0, f"bresp={bresp} (expected OKAY) (cycle {cyc})"
            aw_done = w_done = False
            writes_done += 1
        if rv:
            assert ar_done, f"R asserted before AR handshake (cycle {cyc})"
            assert rresp == 0, f"rresp={rresp} (expected OKAY) (cycle {cyc})"
            assert rdata == 0xDEAD_BEEF, f"rdata=0x{rdata:08x} (cycle {cyc})"
            ar_done = False
            reads_done += 1

        if awv and awr:
            assert writes_done == reads_done, f"AW issued while a read is outstanding (cycle {cyc})"
            assert awa == _wrap_addr(writes_done), (
                f"awaddr=0x{awa:08x} expected 0x{_wrap_addr(writes_done):08x} (cycle {cyc})")
            aw_done = True
        if wv and wr:
            assert wd == _wrap_wdata(writes_done), (
                f"wdata=0x{wd:08x} expected 0x{_wrap_wdata(writes_done):08x} (cycle {cyc})")
            w_done = True
        if arv and arr:
            assert writes_done == reads_done + 1, f"AR issued before write response (cycle {cyc})"
            assert ara == _wrap_addr(reads_done), (
                f"araddr=0x{ara:08x} expected 0x{_wrap_addr(reads_done):08x} (cycle {cyc})")
            ar_done = True

        if reads_done == num_txns:
            break

    assert writes_done == num_txns and reads_done == num_txns, (
        f"expected {num_txns} write/read pairs, got writes={writes_done} reads={reads_done}")
    assert int(dut.status_ok.value) == 1, "status_ok dropped during long run"


def _check_busy_reset(dut, tag):
    """Reset must clear CPU valids and RAM B/R flags immediately and hold status_ok low."""
    _check_cpu_bus_reset(dut, tag)
    assert int(dut.cpu_to_ram_bvalid.value) == 0, f"{tag}: RAM bvalid still set"
    assert int(dut.cpu_to_ram_rvalid.value) == 0, f"{tag}: RAM rvalid still set"
    assert int(dut.status_ok.value) == 0, f"{tag}: status_ok high during reset"


async def _wait_for(dut, pred, max_cycles, what):
    for _ in range(max_cycles):
        await RisingEdge(dut.clk_sys)
        if pred():
            return
    raise AssertionError(f"timed out waiting for {what}")


@cocotb.test()
async def test_soc_reset_mid_transaction(dut):
    """Assert reset while a write response (B) is pending, then while a read
    response (R) is pending. Each reset must clear valids and RAM response flags
    immediately, and the CPU must restart from transaction 0 after release."""
    cocotb.start_soon(Clock(dut.clk_sys, 10, unit="ns").start())

    dut.rst_n.value = 0
    for _ in range(2):
        await RisingEdge(dut.clk_sys)
    dut.rst_n.value = 1

    # Reset while B is pending.
    await _wait_for(dut, lambda: int(dut.cpu_to_ram_bvalid.value) == 1, 100, "B response")
    dut.rst_n.value = 0
    await Timer(1, unit="ns")
    _check_busy_reset(dut, "reset with B pending")

    # Release; the first transaction after reset must start at address 0, data idx 0.
    dut.rst_n.value = 1
    await _wait_for(dut, lambda: int(dut.cpu_to_ram_awvalid.value) == 1, 10, "AW after B reset")
    assert int(dut.cpu_to_ram_awaddr.value) == 0, "awaddr not restarted at 0 after reset"
    assert int(dut.cpu_to_ram_wdata.value) == 0xC0DE_0000, "wdata not restarted at idx 0"

    # Reset while R is pending.
    await _wait_for(dut, lambda: int(dut.cpu_to_ram_rvalid.value) == 1, 100, "R response")
    dut.rst_n.value = 0
    await Timer(1, unit="ns")
    _check_busy_reset(dut, "reset with R pending")

    # Release again and confirm the restarted sequence completes correctly.
    dut.rst_n.value = 1
    await _wait_for(dut, lambda: int(dut.cpu_to_ram_awvalid.value) == 1, 10, "AW after R reset")
    assert int(dut.cpu_to_ram_awaddr.value) == 0, "awaddr not restarted at 0 after R reset"
    await _wait_for(dut, lambda: int(dut.cpu_to_ram_rvalid.value) == 1, 100, "R after restart")
    assert int(dut.cpu_to_ram_rdata.value) == 0xDEAD_BEEF, "rdata wrong after restart"
    assert int(dut.status_ok.value) == 1, "status_ok low after restart"
