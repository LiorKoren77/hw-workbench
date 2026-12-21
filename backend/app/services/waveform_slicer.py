from collections import deque
from pathlib import Path

from pywellen import Waveform


def _select_vars(wave: Waveform, max_signals: int) -> list:
    """First max_signals design variables, skipping tool-internal '$' entries like $rootio."""
    selected = []
    for var in wave.all_vars():
        if var.full_name.startswith("$"):
            continue
        selected.append(var)
        if len(selected) >= max_signals:
            break
    return selected


def _time_steps(wave: Waveform, last_n: int) -> list[int]:
    """The last last_n timestamps (waveform timescale units) where something changed.

    Streams all steps but retains only the tail, so memory stays O(last_n).
    """
    steps: deque[int] = deque(maxlen=max(last_n, 1))
    wave.stream_time_steps(lambda t, _values, _ids: steps.append(t), None)
    return list(steps)


def slice_waveform_tail(
    wave_path: str | Path,
    max_signals: int = 12,
    last_n_steps: int = 15,
) -> str:
    """Returns a compact ASCII table of the last N timestamps in an FST/VCD file."""
    path = Path(wave_path)
    if not path.is_file():
        return f"[pywellen] Waveform file not found: {path}"

    wave = Waveform(str(path))
    time_steps = _time_steps(wave, last_n_steps)
    if not time_steps:
        return "[pywellen] Waveform contains no timestamps."

    variables = _select_vars(wave, max_signals=max_signals)
    if not variables:
        return "[pywellen] No signals found in waveform."

    signals = [(v.full_name, v.signal) for v in variables]
    times = time_steps[-last_n_steps:] if last_n_steps > 0 else []

    # Build aligned ASCII table
    headers = ["time"] + [name for name, _ in signals]
    rows: list[list[str]] = []
    for t in times:
        row = [str(t)]
        for _, sig in signals:
            val = sig.value_at(t)
            row.append("-" if val is None else str(val))
        rows.append(row)

    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows))
        for i in range(len(headers))
    ]
    fmt = lambda cols: " | ".join(c.rjust(widths[i]) for i, c in enumerate(cols))

    lines = [
        fmt(headers),
        "-+-".join("-" * w for w in widths),
        *(fmt(r) for r in rows),
    ]
    return "\n".join(lines)
