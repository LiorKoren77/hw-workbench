"""cocotb tests for soc_top: Piccolo, a RISC-V processor (RV32IM here), runs small programs.

Each test is a program in assembly. To try one of your own, copy test_fibonacci and change the text:

  * The program is put at 0x8000_0000 and starts there; the RAM has 64 KB.
  * `sw x, 0(s0)` prints a number: run_program sets s0 to the address 0xC000_0000, and returns
    all the numbers printed.
  * `done` ends the program, also as a place to jump to (`beqz a2, done`). A program that does not
    get there fails after max_cycles.
  * assemble() at the end of this file knows the RV32IM instructions, labels, .word and the usual
    short forms (li, la, mv, j, call, ret, beqz, ...). Comments start with #.

Every run also checks the rules of the two AXI4 buses (BusMonitor).
"""

import random
import re
import struct

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

BOOT = 0x0000_1000
RAM = 0x8000_0000
PRINT = 0xC000_0000
DONE = 0xC000_0008
CACHE = 4096  # bytes in each of the two caches: addresses this far apart share a place in them


@cocotb.test()
async def test_fibonacci(dut):
    """The first 20 Fibonacci numbers: a loop with additions."""
    printed = await run_program(dut, """
            li   a0, 0          # this number
            li   a1, 1          # the next one
            li   a2, 20         # how many
    loop:   sw   a0, 0(s0)      # print it
            add  a3, a0, a1
            mv   a0, a1
            mv   a1, a3
            addi a2, a2, -1
            bnez a2, loop
            done
    """)
    want = [0, 1]
    while len(want) < 20:
        want.append(want[-1] + want[-2])
    assert printed == want


@cocotb.test()
async def test_multiply_and_divide(dut):
    """All eight instructions of the M extension against Python, also x / 0 and the overflow."""
    rng = random.Random(1)
    pairs = [(7, 0), (0x8000_0000, 0xFFFF_FFFF), (0xFFFF_FFFF, 0xFFFF_FFFF)]
    pairs += [(rng.getrandbits(32), rng.getrandbits(rng.choice((4, 16, 32)))) for _ in range(5)]
    ops = ("mul", "mulh", "mulhsu", "mulhu", "div", "divu", "rem", "remu")
    lines = []
    for a, b in pairs:
        lines += [f"li a0, {a}", f"li a1, {b}"]
        for op in ops:
            lines += [f"{op} a2, a0, a1", "sw a2, 0(s0)"]
    printed = await run_program(dut, "\n".join([*lines, "done"]), max_cycles=20000)
    want = [(op, a, b, m_extension(op, a, b)) for a, b in pairs for op in ops]
    assert len(printed) == len(want)
    wrong = [f"{op} {a:#x}, {b:#x} = {got:#x}, expected {right:#x}"
             for (op, a, b, right), got in zip(want, printed, strict=True) if got != right]
    assert not wrong, "\n".join(wrong)


@cocotb.test()
async def test_sort_in_memory(dut):
    """Bubble sort of 12 numbers in the RAM: loads, stores, the data cache and nested loops."""
    rng = random.Random(2)
    numbers = [rng.randrange(-1000, 1000) for _ in range(12)]
    printed = await run_program(dut, f"""
            la   a0, data
            li   a1, {len(numbers) - 1}         # pairs in this pass
    pass:   mv   a2, a0
            mv   a3, a1
    pair:   lw   a4, 0(a2)
            lw   a5, 4(a2)
            ble  a4, a5, next
            sw   a5, 0(a2)
            sw   a4, 4(a2)
    next:   addi a2, a2, 4
            addi a3, a3, -1
            bnez a3, pair
            addi a1, a1, -1
            bnez a1, pass

            li   a1, {len(numbers)}
            li   a3, {CACHE}
    print:  add  a4, a0, a3     # a load from there takes the cache's place for a0,
            lw   a4, 0(a4)      # so the next one reads the RAM
            lw   a4, 0(a0)
            sw   a4, 0(s0)
            addi a0, a0, 4
            addi a1, a1, -1
            bnez a1, print
            done
    data:   .word {", ".join(str(n) for n in numbers)}
    """)
    assert [signed(x) for x in printed] == sorted(numbers)


@cocotb.test()
async def test_bytes_and_halfwords(dut):
    """Stores of 1, 2 and 4 bytes, and loads with and without sign."""
    places = [8 + 9 * i for i in range(8)]  # each of the 8 bytes of a 64-bit word once
    stores = "\n".join(f"sb a1, {place}(a0)" for place in places)
    printed = await run_program(dut, f"""
            la   a0, data
            li   a1, 0x80
            sb   a1, 1(a0)      # 0x4433_2211 -> 0x4433_8011
            lw   a2, 0(a0)
            sw   a2, 0(s0)
            lb   a2, 1(a0)
            sw   a2, 0(s0)
            lbu  a2, 1(a0)
            sw   a2, 0(s0)
            li   a1, 0xBEEF
            sh   a1, 6(a0)      # 0x8877_6655 -> 0xBEEF_6655
            lw   a2, 4(a0)
            sw   a2, 0(s0)
            lh   a2, 6(a0)
            sw   a2, 0(s0)
            lhu  a2, 6(a0)
            sw   a2, 0(s0)

            li   a1, 0xA5
            {stores}
            li   a3, 18         # all words again, from the RAM: see test_sort_in_memory
    again:  li   a4, {CACHE}
            add  a4, a0, a4
            lw   a4, 0(a4)
            lw   a4, 0(a0)
            sw   a4, 0(s0)
            addi a0, a0, 4
            addi a3, a3, -1
            bnez a3, again
            done
    data:   .word 0x44332211, 0x88776655
            .word 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0
    """)
    memory = bytearray(struct.pack("<18I", 0x4433_8011, 0xBEEF_6655, *[0] * 16))
    for place in places:
        memory[place] = 0xA5
    assert printed[:6] == [0x4433_8011, 0xFFFF_FF80, 0x80, 0xBEEF_6655, 0xFFFF_BEEF, 0xBEEF]
    assert printed[6:] == list(struct.unpack("<18I", memory))


@cocotb.test()
async def test_boot_and_reset(dut):
    """The first instruction comes from the boot address, and a reset at any moment, also in the
    middle of a read or a write, starts the program from the beginning."""
    cocotb.start_soon(Clock(dut.clk_sys, 10, unit="ns").start())
    load(dut, program(f"""
            li   a0, 0
            li   a1, {RAM + 0x4000}
            li   a2, {RAM + 0x4000 + CACHE}   # the same place in the cache: both always read the RAM
    loop:   sw   a0, 0(s0)
            lw   a3, 0(a1)
            lw   a3, 0(a2)
            j    far            # the same for the program: far is {CACHE} bytes from here
            .word {", ".join(["0"] * (CACHE // 4 - 1))}
    far:    addi a0, a0, 1
            j    loop
    """))
    moments = ["imem_arvalid", "imem_rvalid", "dmem_arvalid", "dmem_rvalid", "dmem_awvalid", "dmem_wvalid", "dmem_bvalid"]
    for moment in [*moments, moments[0]]:  # the last round is for the reset before it
        await reset(dut)
        monitor = BusMonitor(dut)
        for _ in range(1000):
            await monitor.sample()
            if len(monitor.printed) >= 2 and dut[moment].value == 1:
                break
        else:
            raise AssertionError(f"No reset during {moment}: it did not come, after printing {monitor.printed[:5]}")
        assert monitor.fetched[:2] == [BOOT, RAM] and monitor.printed == list(range(len(monitor.printed)))
        assert not monitor.errors, "\n".join(monitor.errors)


# ---------------- running a program ----------------

def program(source):
    """The words of a program: s0 = the address for printing, then source."""
    start = assemble(f"li s0, {PRINT}")
    return start + assemble(source, RAM + 4 * len(start))


async def run_program(dut, source, max_cycles=10000):
    """Puts the program into the RAM, resets the SoC and runs it up to `done`. Returns the
    numbers it printed, as unsigned 32-bit values."""
    cocotb.start_soon(Clock(dut.clk_sys, 10, unit="ns").start())
    load(dut, program(source))
    await reset(dut)
    monitor = BusMonitor(dut)
    for cycle in range(1, max_cycles + 1):
        await monitor.sample()
        if monitor.done:
            dut._log.info("The program ended after %d cycles and printed %d numbers", cycle, len(monitor.printed))
            break
    for _ in range(20):  # for the response to the last write
        await monitor.sample()
    if monitor.done and monitor.writes["dmem"]:
        monitor.errors.append("dmem: a write without a response")
    assert not monitor.errors, "\n".join(monitor.errors[:10])
    assert monitor.done, (f"The program did not get to `done` within {max_cycles} cycles; "
                          f"printed so far: {monitor.printed[:20]}")
    return monitor.printed


def load(dut, words):
    """Two instructions in each 64-bit word of the RAM, the first one in the lower half."""
    words = words + [0] * (len(words) % 2)
    for i in range(0, len(words), 2):
        dut.u_ram_0.mem[i // 2].value = words[i] | words[i + 1] << 32


async def reset(dut, cycles=3):
    dut.rst_n.value = 0
    for _ in range(cycles):
        await RisingEdge(dut.clk_sys)
    await FallingEdge(dut.clk_sys)
    assert dut.status_ok.value == 0, "status_ok is high during the reset"
    for name in (f"{bus}_{channel}valid" for bus in ("imem", "dmem") for channel in HELD):
        assert dut[name].value == 0, f"{name} is high during the reset"
    dut.rst_n.value = 1
    await RisingEdge(dut.clk_sys)
    await ReadOnly()
    assert dut.status_ok.value == 1, "status_ok is low after the reset"


# channel of an AXI4 bus: the signals that must keep their value from valid until ready
HELD = {"ar": ("araddr", "arlen", "arid"), "aw": ("awaddr", "awlen", "awid"),
        "w": ("wdata", "wstrb", "wlast"), "r": ("rdata", "rlast", "rid", "rresp"), "b": ("bid", "bresp")}


class BusMonitor:
    """Watches both AXI4 buses: collects what the program prints, and the violations of the rules.
    It samples at falling edges, when every signal has its value for the next rising edge."""

    def __init__(self, dut):
        self.dut = dut
        self.printed, self.fetched, self.errors = [], [], []
        self.done = False
        self.waiting = {}  # (bus, channel): the values when valid was first seen without ready
        # For each bus the bursts under way, the oldest first: [id, address of the next word, words
        # still to come]. A write stays until its response.
        self.reads = {"imem": [], "dmem": []}
        self.writes = {"imem": [], "dmem": []}

    def value(self, bus, name):
        return int(self.dut[f"{bus}_{name}"].value)

    async def sample(self):
        await FallingEdge(self.dut.clk_sys)
        for bus in ("imem", "dmem"):
            for channel, held in HELD.items():
                if not self.value(bus, f"{channel}valid"):
                    if self.waiting.pop((bus, channel), None):
                        self.errors.append(f"{bus}: {channel}valid fell before {channel}ready")
                    continue
                now = tuple(self.value(bus, name) for name in held)
                if self.waiting.get((bus, channel), now) != now:
                    self.errors.append(f"{bus}: {', '.join(held)} changed before {channel}ready")
                if self.value(bus, f"{channel}ready"):
                    self.waiting.pop((bus, channel), None)
                    self.accepted(bus, channel, now)
                else:
                    self.waiting[bus, channel] = now

    def accepted(self, bus, channel, now):
        reads, writes = self.reads[bus], self.writes[bus]
        wrong = None
        if channel in ("ar", "aw"):
            addr, length, burst_id = now
            (reads if channel == "ar" else writes).append([burst_id, addr & ~7, length + 1])
            if channel == "ar" and bus == "imem":
                self.fetched.append(addr)
        elif channel == "r":
            _, last, read_id, resp = now
            if not reads:
                wrong = "read data that was not asked for"
            else:
                reads[0][2] -= 1
                asked_id, _, left = reads[0]
                if (read_id, resp) != (asked_id, 0):
                    wrong = f"a read with id {asked_id} was answered with id {read_id}, rresp {resp}"
                elif last != (left == 0):
                    wrong = f"rlast={last} with {left} words of the burst left"
                if left == 0:
                    reads.pop(0)
        elif channel == "w":
            data, strobe, last = now
            write = next((w for w in writes if w[2]), None)
            if write is None:
                wrong = "write data before its address (AXI4 allows that, this monitor does not)"
            else:
                # The bus has 64 bits: the strobe says which half the program wrote.
                addr = write[1] + (4 if strobe == 0xF0 else 0)
                write[1:] = write[1] + 8, write[2] - 1
                if last != (write[2] == 0):
                    wrong = f"wlast={last} with {write[2]} words of the burst left"
                if addr == PRINT:
                    self.printed.append(data & 0xFFFF_FFFF)
                elif addr == DONE:
                    self.done = True
        elif not writes or writes[0][2]:
            wrong = "a write response without a finished write"
        elif now != (writes[0][0], 0):
            wrong = f"a write with id {writes[0][0]} was answered with id {now[0]}, bresp {now[1]}"
        else:
            writes.pop(0)
        if wrong:
            self.errors.append(f"{bus}: {wrong}")


def signed(x):
    return x - (1 << 32) if x >> 31 else x


def m_extension(op, a, b):
    """What the RISC-V specification says (chapter M), on unsigned 32-bit values."""
    sa, sb = signed(a), signed(b)
    if op.startswith("mul"):
        result = {"mul": a * b, "mulh": sa * sb >> 32, "mulhsu": sa * b >> 32, "mulhu": a * b >> 32}[op]
    elif b == 0:
        result = -1 if op.startswith("div") else a
    elif op in ("divu", "remu"):
        result = a // b if op == "divu" else a % b
    else:
        quotient = abs(sa) // abs(sb) * (-1 if (sa < 0) != (sb < 0) else 1)  # towards 0
        result = quotient if op == "div" else sa - quotient * sb
    return result & 0xFFFF_FFFF


# ---------------- the assembler ----------------

REGISTERS = {name: i for i, name in enumerate(
    "zero ra sp gp tp t0 t1 t2 s0 s1 a0 a1 a2 a3 a4 a5 a6 a7 s2 s3 s4 s5 s6 s7 s8 s9 s10 s11 t3 t4 t5 t6".split())}
REGISTERS |= {f"x{i}": i for i in range(32)} | {"fp": 8}
# name: (funct7, funct3)
R_TYPE = {"add": (0, 0), "sub": (32, 0), "sll": (0, 1), "slt": (0, 2), "sltu": (0, 3), "xor": (0, 4), "srl": (0, 5),
          "sra": (32, 5), "or": (0, 6), "and": (0, 7), "mul": (1, 0), "mulh": (1, 1), "mulhsu": (1, 2),
          "mulhu": (1, 3), "div": (1, 4), "divu": (1, 5), "rem": (1, 6), "remu": (1, 7)}
I_TYPE = {"addi": 0, "slti": 2, "sltiu": 3, "xori": 4, "ori": 6, "andi": 7}
SHIFTS = {"slli": (0, 1), "srli": (0, 5), "srai": (32, 5)}
LOADS = {"lb": 0, "lh": 1, "lw": 2, "lbu": 4, "lhu": 5}
STORES = {"sb": 0, "sh": 1, "sw": 2}
BRANCHES = {"beq": 0, "bne": 1, "blt": 4, "bge": 5, "bltu": 6, "bgeu": 7}
SWAPPED = {"bgt": "blt", "ble": "bge", "bgtu": "bltu", "bleu": "bgeu"}
WITH_ZERO = {"beqz": "beq", "bnez": "bne", "bltz": "blt", "bgez": "bge"}
OPERANDS = {  # how many each instruction takes
    **dict.fromkeys(("nop", "ret", "done", "ecall", "ebreak", "fence"), 0),
    **dict.fromkeys(("j", "call", "jr"), 1),
    **dict.fromkeys(("li", "la", "mv", "not", "neg", "seqz", "snez", "lui", "auipc", "jal", "jalr"), 2),
    **dict.fromkeys((*LOADS, *STORES, *WITH_ZERO), 2),
    **dict.fromkeys((*R_TYPE, *I_TYPE, *SHIFTS, *BRANCHES, *SWAPPED), 3),
}


def expand(op, args):
    """The short forms, as the instructions they stand for."""
    if op in ("li", "la"):
        rd, what = args
        if op == "li" and re.match(r"-?\d", what) and -2048 <= signed(word(int(what, 0))) < 2048:
            return [("addi", [rd, "x0", str(signed(word(int(what, 0))))])]
        return [("lui", [rd, f"%hi({what})"]), ("addi", [rd, rd, f"%lo({what})"])]
    if op in SWAPPED:
        return [(SWAPPED[op], [args[1], args[0], args[2]])]
    if op in WITH_ZERO:
        return [(WITH_ZERO[op], [args[0], "x0", args[1]])]
    short = {"nop": ("addi", ["x0", "x0", "0"]), "ret": ("jalr", ["x0", "0(ra)"]), "mv": ("addi", [*args, "0"]),
             "not": ("xori", [*args, "-1"]), "neg": ("sub", [*args[:1], "x0", *args[1:]]), "j": ("jal", ["x0", *args]),
             "call": ("jal", ["ra", *args]), "jr": ("jalr", ["x0", f"0({''.join(args)})"]),
             "seqz": ("sltiu", [*args, "1"]), "snez": ("sltu", [*args[:1], "x0", *args[1:]])}
    if op == "done":  # the store, and a loop for the cycles until the testbench has seen it
        return [("lui", ["t6", str(DONE >> 12)]), ("sw", ["x0", f"{DONE & 0xFFF}(t6)"]), ("jal", ["x0", "."])]
    return [short.get(op, (op, args))]


def word(v):
    """A number of 32 bits, with or without sign, as it is in memory."""
    if not -(1 << 31) <= v < 1 << 32:
        raise ValueError(f"{v:#x} does not fit in 32 bits")
    return v & 0xFFFF_FFFF


def assemble(source, base=RAM):
    """The program as a list of 32-bit words. An error names the line."""
    labels, steps, end = {}, [], {}
    for number, line in enumerate(source.splitlines(), 1):
        text = line.split("#")[0].strip()
        try:
            while m := re.match(r"([^\s:]+):\s*", text):
                if not re.fullmatch(r"[A-Za-z_]\w*", m.group(1)) or m.group(1) in labels:
                    raise ValueError("a label needs a name of its own, of letters, digits and _, no digit first")
                labels[m.group(1)] = base + 4 * len(steps)
                text = text[m.end():]
            if not text:
                continue
            op, *rest = text.split(maxsplit=1)
            if op == "done":
                end = {"done": base + 4 * len(steps)}  # a label too, if there is no other of that name
            args = [a.strip() for a in rest[0].split(",")] if rest else []
            if op == ".word" and args:
                steps += [(number, text, op, [a]) for a in args]
            elif op not in OPERANDS:
                raise ValueError("unknown instruction, or .word without a number")
            elif len(args) != OPERANDS[op]:
                raise ValueError(f"{op} takes {OPERANDS[op]} operand(s), not {len(args)}")
            else:
                steps += [(number, text, *step) for step in expand(op, args)]
        except ValueError as exc:
            raise ValueError(f"line {number}: cannot read '{text}' ({exc})") from None
    words, labels = [], end | labels
    for number, text, op, args in steps:
        try:
            words.append(encode(op, args, base + 4 * len(words), labels))
        except KeyError as exc:
            raise ValueError(f"line {number}: cannot assemble '{text}' (no register is called {exc})") from None
        except ValueError as exc:
            raise ValueError(f"line {number}: cannot assemble '{text}' ({exc})") from None
    return words


def encode(op, args, pc, labels):
    def value(text, low, high):
        if m := re.fullmatch(r"%(hi|lo)\((.+)\)", text):  # the two halves, for lui and addi
            whole = word(value(m.group(2), -(1 << 31), (1 << 32) - 1))
            low12 = signed((whole & 0xFFF) << 20) >> 20
            v = low12 if m.group(1) == "lo" else (whole - low12 & 0xFFFF_FFFF) >> 12
        elif text == "." or text in labels:
            v = labels.get(text, pc)
        elif re.match(r"-?\d", text):
            v = int(text, 0)
        else:
            raise ValueError(f"{text} is not a number or a label")
        if not low <= v <= high:
            raise ValueError(f"{text} is not from {low} to {high}")
        return v

    def offset(text, bits):
        """To a label, from this instruction."""
        v = value(text, 0, (1 << 32) - 1) - pc
        if v % 2 or not -(1 << bits - 1) <= v < 1 << bits - 1:
            raise ValueError(f"{text} is too far away")
        return v

    def at(text):  # 8(sp)
        m = re.fullmatch(r"(.*)\((\w+)\)", text)
        if not m:
            raise ValueError(f"expected offset(register), not {text}")
        return value(m.group(1).strip() or "0", -2048, 2047) & 0xFFF, reg[m.group(2)] << 15

    reg = REGISTERS
    if op == ".word":
        return word(value(args[0], -(1 << 31), (1 << 32) - 1))
    if op in ("ecall", "ebreak", "fence"):
        return {"ecall": 0x73, "ebreak": 0x10_0073, "fence": 0x0FF0_000F}[op]
    if op in STORES:
        imm, rs1 = at(args[1])
        return imm >> 5 << 25 | reg[args[0]] << 20 | rs1 | STORES[op] << 12 | (imm & 31) << 7 | 0x23
    if op in BRANCHES:
        v = offset(args[2], 13)
        return ((v >> 12 & 1) << 31 | (v >> 5 & 63) << 25 | reg[args[1]] << 20 | reg[args[0]] << 15
                | BRANCHES[op] << 12 | (v >> 1 & 15) << 8 | (v >> 11 & 1) << 7 | 0x63)
    rd = reg[args[0]] << 7
    if op in R_TYPE:
        f7, f3 = R_TYPE[op]
        return f7 << 25 | reg[args[2]] << 20 | reg[args[1]] << 15 | f3 << 12 | rd | 0x33
    if op in I_TYPE:
        return (value(args[2], -2048, 2047) & 0xFFF) << 20 | reg[args[1]] << 15 | I_TYPE[op] << 12 | rd | 0x13
    if op in SHIFTS:
        f7, f3 = SHIFTS[op]
        return f7 << 25 | value(args[2], 0, 31) << 20 | reg[args[1]] << 15 | f3 << 12 | rd | 0x13
    if op in LOADS or op == "jalr":
        imm, rs1 = at(args[1])
        return imm << 20 | rs1 | (LOADS[op] << 12 | 0x03 if op in LOADS else 0x67) | rd
    if op in ("lui", "auipc"):
        return value(args[1], 0, 0xF_FFFF) << 12 | rd | (0x37 if op == "lui" else 0x17)
    v = offset(args[1], 21)  # jal
    return (v >> 20 & 1) << 31 | (v >> 1 & 1023) << 21 | (v >> 11 & 1) << 20 | (v >> 12 & 255) << 12 | rd | 0x6F
