"""cocotb tests for soc_top (cpu_stub master -> ram_stub slave over AXI4-Lite).

Expected behaviour is taken from the RTL comments and spec/soc_spec.json:
  * cpu_stub issues write-then-read pairs to the RAM window, addr = txn*4,
    wdata = 0xC0DE_0000 | txn, with an 8-bit transaction counter.
  * ram_stub returns OKAY and a constant 0xDEAD_BEEF on reads.
  * status_ok follows rst_n.

A passive monitor samples the CPU->RAM bus on falling edges (values are
stable until the next rising edge, where handshakes happen) and records
protocol violations. Tests assert that the monitor recorded no errors.
"""

import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

OKAY = 0
RDATA_STUB = 0xDEAD_BEEF


def expected_addr(txn):
    return (txn & 0xFF) * 4


def expected_wdata(txn):
    return 0xC0DE_0000 | (txn & 0xFF)


class BusMonitor:
    """Protocol checker for the cpu_to_ram AXI4-Lite bus."""

    def __init__(self, dut):
        self.dut = dut
        self.errors = []
        self.reset_state()

    def reset_state(self):
        self.aw_hs = 0      # AW handshakes completed
        self.w_hs = 0       # W handshakes completed
        self.b_hs = 0       # B handshakes completed
        self.ar_hs = 0      # AR handshakes completed
        self.r_hs = 0       # R handshakes completed
        self.prev = None    # previous-cycle sample for stability checks

    def record_error(self, msg):
        self.errors.append(msg)
        self.dut._log.error(msg)

    def take_sample(self):
        d = self.dut
        return {
            "awv": int(d.cpu_to_ram_awvalid.value),
            "awr": int(d.cpu_to_ram_awready.value),
            "awa": int(d.cpu_to_ram_awaddr.value),
            "wv": int(d.cpu_to_ram_wvalid.value),
            "wr": int(d.cpu_to_ram_wready.value),
            "wd": int(d.cpu_to_ram_wdata.value),
            "bv": int(d.cpu_to_ram_bvalid.value),
            "br": int(d.cpu_to_ram_bready.value),
            "bresp": int(d.cpu_to_ram_bresp.value),
            "arv": int(d.cpu_to_ram_arvalid.value),
            "arr": int(d.cpu_to_ram_arready.value),
            "ara": int(d.cpu_to_ram_araddr.value),
            "rv": int(d.cpu_to_ram_rvalid.value),
            "rr": int(d.cpu_to_ram_rready.value),
            "rdata": int(d.cpu_to_ram_rdata.value),
            "rresp": int(d.cpu_to_ram_rresp.value),
        }

    async def run(self):
        while True:
            await FallingEdge(self.dut.clk_sys)
            if int(self.dut.rst_n.value) == 0:
                self.reset_state()
                continue
            s = self.take_sample()
            p = self.prev

            # Valid and payload must hold until ready (AXI rule).
            if p is not None:
                if p["awv"] and not p["awr"] and (not s["awv"] or s["awa"] != p["awa"]):
                    self.record_error("AW valid/addr changed before awready")
                if p["wv"] and not p["wr"] and (not s["wv"] or s["wd"] != p["wd"]):
                    self.record_error("W valid/data changed before wready")
                if p["arv"] and not p["arr"] and (not s["arv"] or s["ara"] != p["ara"]):
                    self.record_error("AR valid/addr changed before arready")
                if p["bv"] and not p["br"] and (not s["bv"] or s["bresp"] != p["bresp"]):
                    self.record_error("B valid/resp changed before bready")
                if p["rv"] and not p["rr"] and (not s["rv"] or s["rdata"] != p["rdata"]):
                    self.record_error("R valid/data changed before rready")

            # Responses: must follow their request handshakes; checked before
            # this edge's request handshakes are counted.
            if s["bv"] and s["br"]:
                if self.b_hs >= min(self.aw_hs, self.w_hs):
                    self.record_error(f"B handshake #{self.b_hs} without completed AW+W")
                if s["bresp"] != OKAY:
                    self.record_error(f"bresp={s['bresp']} (expected OKAY)")
                self.b_hs += 1
            if s["rv"] and s["rr"]:
                if self.r_hs >= self.ar_hs:
                    self.record_error(f"R handshake #{self.r_hs} without AR")
                if s["rresp"] != OKAY:
                    self.record_error(f"rresp={s['rresp']} (expected OKAY)")
                if s["rdata"] != RDATA_STUB:
                    self.record_error(f"rdata=0x{s['rdata']:08x} (expected 0xdeadbeef)")
                self.r_hs += 1

            # Request handshakes. Strict sequencing: one transaction in flight.
            if s["awv"] and s["awr"]:
                if self.aw_hs != self.r_hs:
                    self.record_error(f"AW #{self.aw_hs} issued while a read is outstanding")
                if s["awa"] != expected_addr(self.aw_hs):
                    self.record_error(f"AW #{self.aw_hs} addr=0x{s['awa']:08x} "
                                      f"expected 0x{expected_addr(self.aw_hs):08x}")
                self.aw_hs += 1
            if s["wv"] and s["wr"]:
                if s["wd"] != expected_wdata(self.w_hs):
                    self.record_error(f"W #{self.w_hs} data=0x{s['wd']:08x} "
                                      f"expected 0x{expected_wdata(self.w_hs):08x}")
                self.w_hs += 1
            if s["arv"] and s["arr"]:
                if self.b_hs != self.ar_hs + 1:
                    self.record_error(f"AR #{self.ar_hs} not preceded by its write response")
                if s["ara"] != expected_addr(self.ar_hs):
                    self.record_error(f"AR #{self.ar_hs} addr=0x{s['ara']:08x} "
                                      f"expected 0x{expected_addr(self.ar_hs):08x}")
                self.ar_hs += 1

            self.prev = s


async def start_clock(dut):
    cocotb.start_soon(Clock(dut.clk_sys, 10, unit="ns").start())


async def reset_dut(dut, cycles=2):
    dut.rst_n.value = 0
    for _ in range(cycles):
        await RisingEdge(dut.clk_sys)
    dut.rst_n.value = 1


async def wait_for_reads(dut, mon, target, max_cycles):
    """Wait until `target` read responses have completed (or time out)."""
    for _ in range(max_cycles):
        await RisingEdge(dut.clk_sys)
        if mon.r_hs >= target:
            return
    raise AssertionError(f"timeout: only {mon.r_hs}/{target} read responses "
                         f"after {max_cycles} cycles (aw={mon.aw_hs} b={mon.b_hs})")


def check_cpu_idle(dut, tag):
    """While reset is asserted the CPU master must be idle at reset values."""
    for sig in ("cpu_to_ram_awvalid", "cpu_to_ram_wvalid", "cpu_to_ram_arvalid"):
        assert int(getattr(dut, sig).value) == 0, f"{tag}: {sig} asserted"
    for sig in ("cpu_to_ram_awaddr", "cpu_to_ram_araddr", "cpu_to_ram_wdata"):
        assert int(getattr(dut, sig).value) == 0, f"{tag}: {sig} non-zero"


@cocotb.test()
async def test_reset_and_status(dut):
    """status_ok is low during reset, high after release, and tracks an
    asynchronous reset glitch between clock edges."""
    await start_clock(dut)

    dut.rst_n.value = 0
    await RisingEdge(dut.clk_sys)
    await RisingEdge(dut.clk_sys)
    assert int(dut.status_ok.value) == 0, "status_ok high while in reset"
    check_cpu_idle(dut, "reset")

    dut.rst_n.value = 1
    await RisingEdge(dut.clk_sys)
    assert int(dut.status_ok.value) == 1, "status_ok low after reset release"

    # Sub-cycle asynchronous reset glitch.
    await Timer(2, unit="ns")
    dut.rst_n.value = 0
    await Timer(1, unit="ns")
    assert int(dut.status_ok.value) == 0, "status_ok did not follow async reset assert"
    check_cpu_idle(dut, "async glitch")
    dut.rst_n.value = 1
    await Timer(1, unit="ns")
    assert int(dut.status_ok.value) == 1, "status_ok did not follow async reset release"


@cocotb.test()
async def test_write_read_protocol(dut):
    """Four write-then-read transactions with full AXI4-Lite protocol checks:
    addresses, write data, OKAY responses, read data, valid/payload stability,
    and strict write-response-before-read ordering."""
    await start_clock(dut)
    mon = BusMonitor(dut)
    cocotb.start_soon(mon.run())

    await reset_dut(dut)
    await wait_for_reads(dut, mon, target=4, max_cycles=300)
    await Timer(1, unit="ns")  # let the monitor process the last falling edge

    assert not mon.errors, "protocol errors:\n  " + "\n  ".join(mon.errors)
    assert (mon.aw_hs, mon.w_hs, mon.b_hs, mon.ar_hs, mon.r_hs) == (4, 4, 4, 4, 4), (
        f"counts aw={mon.aw_hs} w={mon.w_hs} b={mon.b_hs} ar={mon.ar_hs} r={mon.r_hs}")
    assert int(dut.status_ok.value) == 1, "status_ok dropped during traffic"


@cocotb.test()
async def test_txn_counter_wrap(dut):
    """260 write/read pairs: the 8-bit transaction counter wraps past 255 back
    to 0, and addresses and write data must wrap with it."""
    await start_clock(dut)
    mon = BusMonitor(dut)
    cocotb.start_soon(mon.run())

    await reset_dut(dut)
    await wait_for_reads(dut, mon, target=260, max_cycles=4000)
    await Timer(1, unit="ns")

    assert not mon.errors, "protocol errors:\n  " + "\n  ".join(mon.errors[:10])
    assert mon.r_hs == 260, f"expected 260 reads, got {mon.r_hs}"
    assert int(dut.status_ok.value) == 1, "status_ok dropped during long run"


@cocotb.test()
async def test_reset_mid_traffic(dut):
    """Asynchronous reset in the middle of a transaction must idle the CPU
    bus at once, and the next run must restart the counter from zero."""
    await start_clock(dut)
    mon = BusMonitor(dut)
    cocotb.start_soon(mon.run())

    await reset_dut(dut)
    await wait_for_reads(dut, mon, target=2, max_cycles=300)

    # Assert reset while the CPU is mid-transaction (no edge alignment).
    await Timer(1, unit="ns")
    dut.rst_n.value = 0
    await Timer(1, unit="ns")
    check_cpu_idle(dut, "mid-traffic reset")
    assert int(dut.cpu_to_ram_bvalid.value) == 0, "RAM bvalid still set after reset"
    assert int(dut.cpu_to_ram_rvalid.value) == 0, "RAM rvalid still set after reset"
    assert int(dut.status_ok.value) == 0, "status_ok high during reset"
    await RisingEdge(dut.clk_sys)  # monitor observes the reset level
    await RisingEdge(dut.clk_sys)

    # Release and run again: monitor counters restart, so addresses restart at 0.
    mon.errors.clear()
    dut.rst_n.value = 1
    await wait_for_reads(dut, mon, target=4, max_cycles=300)
    await Timer(1, unit="ns")

    assert not mon.errors, "protocol errors after reset:\n  " + "\n  ".join(mon.errors)
    assert int(dut.status_ok.value) == 1, "status_ok low after reset release"


@cocotb.test()
async def test_reset_at_random_phases(dut):
    """Repeated asynchronous resets at random points in the transaction cycle,
    so reset lands in the write, B-wait, read and R-wait phases. Each reset
    must idle the bus and clear the RAM's bvalid/rvalid; after release the bus
    must restart at address 0 with no protocol errors."""
    rng = random.Random(1234)
    await start_clock(dut)
    mon = BusMonitor(dut)
    cocotb.start_soon(mon.run())

    await reset_dut(dut)
    for it in range(24):
        # Run a random number of cycles plus a random sub-cycle offset.
        for _ in range(rng.randint(0, 9)):
            await RisingEdge(dut.clk_sys)
        await Timer(rng.randint(1, 9), unit="ns")

        dut.rst_n.value = 0
        await Timer(1, unit="ns")
        assert int(dut.status_ok.value) == 0, f"iter {it}: status_ok high in reset"
        check_cpu_idle(dut, f"iter {it} random reset")
        assert int(dut.cpu_to_ram_bvalid.value) == 0, f"iter {it}: bvalid set in reset"
        assert int(dut.cpu_to_ram_rvalid.value) == 0, f"iter {it}: rvalid set in reset"

        # Hold reset across one or more falling edges so the monitor observes it
        # (it resets its counters on falling-edge samples with rst_n low).
        for _ in range(rng.randint(1, 3)):
            await FallingEdge(dut.clk_sys)
            await RisingEdge(dut.clk_sys)

        dut.rst_n.value = 1
        await wait_for_reads(dut, mon, target=3, max_cycles=300)
        await Timer(1, unit="ns")
        assert not mon.errors, f"iter {it}: protocol errors after reset:\n  " + "\n  ".join(mon.errors)
        assert int(dut.status_ok.value) == 1, f"iter {it}: status_ok low after release"
