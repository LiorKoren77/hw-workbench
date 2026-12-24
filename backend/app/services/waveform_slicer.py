from collections import deque
from decimal import Decimal
from pathlib import Path

from pywellen import Waveform

MAX_CELL_CHARS = 200  # a testbench can write a waveform with any names and values


def _select_vars(wave: Waveform, max_signals: int) -> tuple[list, int]:
    """The first max_signals design variables, without tool-internal '$' entries like $rootio,
    and how many more there are."""
    selected, more = [], 0
    for var in wave.all_vars():
        if var.full_name.startswith("$"):
            continue
        if len(selected) < max_signals:
            selected.append(var)
        else:
            more += 1
    return selected, more


def _time_steps(wave: Waveform, last_n: int, until: int | None = None) -> list[int]:
    """The last last_n timestamps (waveform timescale units) where something changed, up to
    `until`. Streams all steps but retains only the tail, so memory stays O(last_n).
    """
    steps: deque[int] = deque(maxlen=max(last_n, 1))
    wave.stream_time_steps(lambda t, _values, _ids: steps.append(t) if until is None or t <= until else None, None)
    return list(steps)


def _cell(value: object) -> str:
    text = str(value)
    return text if len(text) <= MAX_CELL_CHARS else text[: MAX_CELL_CHARS - 3] + "..."


_PER_NS = {"fs": Decimal(10) ** 6, "ps": Decimal(1000), "ns": Decimal(1), "us": Decimal("1e-3"),
           "ms": Decimal("1e-6"), "s": Decimal("1e-9")}


def _in_time_steps(ns: str, timescale) -> int | None:
    """A time in ns in the units of the waveform; None if it does not say what those are."""
    per_ns = _PER_NS.get(str(timescale.unit)) if timescale is not None and timescale.factor > 0 else None
    return int(Decimal(ns) * per_ns / timescale.factor) if per_ns is not None else None


def slice_waveform_tail(
    wave_path: str | Path,
    max_signals: int = 12,
    last_n_steps: int = 15,
    failed_test: str | None = None,
    until_ns: str | None = None,
) -> str:
    """A compact ASCII table of the last time steps in an FST/VCD file, or of the last ones of
    failed_test, which ended at until_ns: the tests run one after the other in one file. The
    first line says which."""
    path = Path(wave_path)
    if not path.is_file():
        return f"[pywellen] Waveform file not found: {path}"

    wave = Waveform(str(path))
    until = _in_time_steps(until_ns, wave.timescale) if until_ns is not None else None
    time_steps = _time_steps(wave, last_n_steps, until)
    if not time_steps:
        return "[pywellen] Waveform contains no timestamps" + (
            f" up to {until_ns} ns, where {_shown(failed_test or 'the test')} failed." if until is not None else ".")

    variables, more = _select_vars(wave, max_signals=max_signals)
    if not variables:
        return "[pywellen] No signals found in waveform."

    if until is not None:
        title = f"The last time steps of {_shown(failed_test or 'the test')}, which failed at {until_ns} ns:"
    else:
        title = "The last time steps of the simulation" + (
            f" (when {_shown(failed_test)} failed is not known; it may have been earlier):" if failed_test else ":")

    # Build aligned ASCII table
    unit = wave.timescale
    headers = ["time" if unit is None else f"time ({unit})", *(_cell(v.full_name) for v in variables)]
    rows = [[str(t), *(_formal_value(v.signal.value_at(t), v.bitwidth) for v in variables)] for t in time_steps]
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows))
        for i in range(len(headers))
    ]
    fmt = lambda cols: " | ".join(c.rjust(widths[i]) for i, c in enumerate(cols))

    lines = [
        title,
        fmt(headers),
        "-+-".join("-" * w for w in widths),
        *(fmt(r) for r in rows),
        "(values are unsigned: decimal up to 8 bits, hexadecimal above)",
    ]
    if more:
        lines.append(f"({more} more signal(s) not shown)")
    return "\n".join(lines)


# ---------------- formal counterexamples ----------------
#
# A SymbiYosys trace (written by yosys-smtbmc, also when replaying an abc result) has
# smt_step, the step number, changing at time 10*step, with the clock low again at
# 10*step+5; the design's signals sit under the top module's scope. The table has one row
# per step. formal_check runs this file as its own jailed process (see __main__ below),
# so parsing the trace, however large, cannot take the app's memory.

_CLOCK_NAMES = {"clk", "clock", "CLK"}
_MAX_NAME = 48
_MAX_HEX_DIGITS = 16  # wider values show their first and last 8 hex digits


def _shown(name: str) -> str:
    clean = "".join(c if c.isprintable() and c not in "|" else "?" for c in name)
    return clean if len(clean) <= _MAX_NAME else clean[: _MAX_NAME - 3] + "..."


def _formal_value(val, width: int | None) -> str:
    if val is None:
        return "-"
    if isinstance(val, int):
        width = max(width or 0, val.bit_length())  # the file can give a width that is too small
        if width <= 8:
            return _shown(str(val))
        digits = (width + 3) // 4
        if digits <= _MAX_HEX_DIGITS:
            return f"0x{val:0{digits}x}"
        top = val >> (4 * (digits - 8))
        return f"0x{top:08x}..{val & 0xFFFFFFFF:08x}"
    return _shown(str(val))


def _step_times(wave: Waveform, step_var, keep: int) -> tuple[list[tuple[int, int]], int]:
    """((step, time) of the last `keep` steps, from smt_step, or time // 10 without it;
    how many earlier steps there were). Memory stays O(keep)."""
    out: deque[tuple[int, int]] = deque(maxlen=max(keep, 1))
    total = 0
    last = None
    signal = step_var.signal if step_var is not None else None

    def seen(t: int, _values, _ids) -> None:
        nonlocal last, total
        step = signal.value_at(t) if signal is not None else (t // 10 if t % 10 == 0 else None)
        if isinstance(step, int) and step != last:
            out.append((step, t))
            last = step
            total += 1

    wave.stream_time_steps(seen, None)
    return list(out), total - len(out)


def slice_formal_trace(
    wave_path: str | Path,
    top: str,
    wanted: list[str] | None = None,
    mark_step: int | None = None,
    max_signals: int = 16,
    last_n_steps: int = 20,
) -> str:
    """One row per step of a SymbiYosys trace: the last last_n_steps steps, the signals in
    wanted (names below the top module, e.g. "q" or "u_fifo.count") first, then the top
    module's own signals, then deeper ones, up to max_signals. mark_step's row is marked."""
    wave = Waveform(str(wave_path))
    step_var = None
    by_name: dict[str, object] = {}
    for var in wave.all_vars():
        full = var.full_name
        if full == "smt_step":
            step_var = var
            continue
        if not full.startswith(top + "."):
            continue
        rel = full[len(top) + 1:]
        if any(p.startswith("$") or p == "_witness_" for p in rel.split(".")):
            continue
        by_name.setdefault(rel, var)

    notes: list[str] = []
    chosen: list[str] = []
    for name in wanted or []:
        if name in by_name and name not in chosen:
            chosen.append(name)
        elif name not in by_name:
            notes.append(f"not in the trace: {_shown(name)}")
    rest = sorted(
        (n for n in by_name if n not in chosen and n not in _CLOCK_NAMES),
        key=lambda n: n.count("."),
    )
    room = max(max_signals - len(chosen), 0)
    if len(rest) > room:
        notes.append(f"{len(rest) - room} more signal(s) not shown; name them in trace_signals")
    chosen += rest[:room]
    chosen = chosen[:max_signals]
    if not chosen:
        return "No signals of the top module in the trace."

    steps, skipped = _step_times(wave, step_var, last_n_steps)
    if not steps:
        return "The trace has no steps."

    marked = any(step == mark_step for step, _ in steps)
    headers = ["", "step", *(_shown(n) for n in chosen)] if marked else ["step", *(_shown(n) for n in chosen)]
    rows = []
    for step, t in steps:
        cells = ["fails" if step == mark_step else "", str(step)] if marked else [str(step)]
        for n in chosen:
            var = by_name[n]
            cells.append(_formal_value(var.signal.value_at(t), var.bitwidth))
        rows.append(cells)
    widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]

    def fmt(cols: list[str]) -> str:
        return " | ".join(c.rjust(widths[i]) for i, c in enumerate(cols)).rstrip()

    lines = []
    if skipped:
        lines.append(f"({skipped} earlier step(s) not shown)")
    lines += [fmt(headers), "-+-".join("-" * w for w in widths), *(fmt(r) for r in rows)]
    lines += [f"({n})" for n in notes]
    return "\n".join(lines)


def _main(argv: list[str]) -> int:
    """Print the table of slice_formal_trace or slice_waveform_tail."""
    if len(argv) < 4 or argv[0] not in ("formal", "tail"):
        print("usage: waveform_slicer.py formal <trace.vcd> <top> <step|-> [signal ...]\n"
              "       waveform_slicer.py tail <wave.fst> <failed test or ''> <its end in ns or ''>")
        return 2
    kind, path, name, mark, *wanted = argv
    try:
        if kind == "formal":
            print(slice_formal_trace(path, name, wanted, None if mark == "-" else int(mark)))
        else:
            print(slice_waveform_tail(path, failed_test=name or None, until_ns=mark or None))
    except Exception as exc:  # noqa: BLE001 - reported to the caller on stdout
        print(f"Cannot read the trace: {type(exc).__name__}: {exc}"[:500])
        return 1
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))
