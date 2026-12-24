import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.adapters import verilator_sim
from app.adapters.verilator_sim import VerilatorSimAdapter
from app.models import ToolRunResult
from app.services import run_service, waveform_slicer
from app.services.run_service import RunService, RunState
from app.services.waveform_slicer import _time_steps, slice_waveform_tail

REAL_FST = Path(__file__).resolve().parents[2] / "workspace" / "tb" / "dump.fst"


class FakeWave:
    def stream_time_steps(self, cb, _):
        for t in range(1000):
            cb(t, None, None)


def test_time_steps_keeps_only_tail():
    assert _time_steps(FakeWave(), 5) == [995, 996, 997, 998, 999]


@pytest.mark.skipif(not REAL_FST.is_file(), reason="no sample fst")
def test_real_fst_tail():
    out = slice_waveform_tail(REAL_FST, last_n_steps=3)
    lines = out.splitlines()
    assert lines[0] == "The last time steps of the simulation:" and lines[1].startswith("time (")
    assert len([line for line in lines[3:] if not line.startswith("(")]) == 3
    assert "0xc0de" in out and "more signal(s) not shown)" in lines[-1]


def test_preview_runs_off_loop(monkeypatch, tmp_path):
    asyncio.run(_test_preview_runs_off_loop(monkeypatch, tmp_path))


async def _test_preview_runs_off_loop(monkeypatch, tmp_path):
    import time

    (tmp_path / "a.fst").write_bytes(b"x")
    monkeypatch.setattr(verilator_sim, "slice_waveform_tail", lambda p, **_: (time.sleep(0.3), "T")[1])
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    t = asyncio.create_task(ticker())
    prev = await VerilatorSimAdapter()._preview_waveform(tmp_path)
    t.cancel()
    assert prev.table == "T"
    assert ticks >= 10


def test_preview_timeout_is_error(monkeypatch, tmp_path):
    asyncio.run(_test_preview_timeout_is_error(monkeypatch, tmp_path))


async def _test_preview_timeout_is_error(monkeypatch, tmp_path):
    import time

    (tmp_path / "a.fst").write_bytes(b"x")
    monkeypatch.setattr(verilator_sim, "WAVEFORM_PREVIEW_TIMEOUT_S", 0.05)
    monkeypatch.setattr(verilator_sim, "slice_waveform_tail", lambda p, **_: (time.sleep(0.3), "T")[1])
    prev = await VerilatorSimAdapter()._preview_waveform(tmp_path)
    assert "timed out" in prev.error


def _svc():
    return RunService(registry=None)  # type: ignore[arg-type]


class _Signal:
    def __init__(self, name, value):
        self.full_name, self.value, self.signal = name, value, self
        self.bitwidth = value.bit_length() if isinstance(value, int) else None

    def value_at(self, _t):
        return self.value


def test_the_table_stays_small_with_any_names_and_values(monkeypatch, tmp_path):
    class Wave:
        timescale = None

        def __init__(self, _path):
            pass

        def stream_time_steps(self, step, _ids):
            for t in range(100):
                step(t, None, None)

        def all_vars(self):
            return [_Signal("n" * 60_000, 1), _Signal("wide", 2**65_535), _Signal("text", "x" * 65_536),
                    _Signal("small", 255)]

    monkeypatch.setattr(waveform_slicer, "Waveform", Wave)
    (tmp_path / "a.fst").write_bytes(b"x")
    table = slice_waveform_tail(tmp_path / "a.fst")
    assert len(table) < 19 * 4 * 210
    assert "0x80000000..00000000" in table and "255" in table and "nnn..." in table and "xxx..." in table


def _wave(monkeypatch, tmp_path, factor=1, unit="ps", signals=1):
    """A waveform with a step every 5 ns, at the end of which `t` holds the step's number."""
    class Wave:
        timescale = SimpleNamespace(factor=factor, unit=unit)

        def __init__(self, _path):
            pass

        def stream_time_steps(self, step, _ids):
            for i in range(200):
                step(i * 5000 // factor, None, None)

        def all_vars(self):
            return [_Signal("$rootio.t", 0), *(_Signal(f"top.s{i}", 7) for i in range(signals))]

    monkeypatch.setattr(waveform_slicer, "Waveform", Wave)
    (tmp_path / "a.fst").write_bytes(b"x")
    return tmp_path / "a.fst"


def _times(table):
    return [int(line.split("|")[0]) for line in table.splitlines()[3:] if "|" in line]


def test_the_table_ends_where_the_test_failed(monkeypatch, tmp_path):
    """The tests run one after the other, so the end of the file is the end of the last one."""
    path = _wave(monkeypatch, tmp_path, signals=14)
    table = slice_waveform_tail(path, last_n_steps=3, failed_test="test_1", until_ns="35.001")
    assert table.startswith("The last time steps of test_1, which failed at 35.001 ns:\n")
    assert _times(table) == [25_000, 30_000, 35_000] and "(2 more signal(s) not shown)" in table
    # The same time in the units of another waveform.
    table = slice_waveform_tail(_wave(monkeypatch, tmp_path, factor=10), last_n_steps=1, failed_test="t", until_ns="35")
    assert _times(table) == [3500]
    # Not known when it failed: the end of the file, and it says so.
    for unit, until, factor in (("ps", None, 1), ("Unknown", "35", 1), ("ps", "35", 0)):
        path = _wave(monkeypatch, tmp_path, unit=unit)
        waveform_slicer.Waveform.timescale.factor = factor
        table = slice_waveform_tail(path, failed_test="test_1", until_ns=until)
        assert "(when test_1 failed is not known; it may have been earlier):" in table.splitlines()[0]
        assert _times(table)[-1] == 995_000


def test_a_waveform_that_starts_after_the_failure(monkeypatch, tmp_path):
    path = _wave(monkeypatch, tmp_path)
    monkeypatch.setattr(waveform_slicer.Waveform, "stream_time_steps", lambda _self, step, _ids: step(50_000, None, None))
    assert slice_waveform_tail(path, failed_test="test_1", until_ns="35.0") == (
        "[pywellen] Waveform contains no timestamps up to 35.0 ns, where test_1 failed.")


@pytest.mark.parametrize("width", [None, 0, 1, 8, 16])
def test_a_value_wider_than_its_signal_is_cut_too(width):
    assert waveform_slicer._formal_value(2**65_535, width) == "0x80000000..00000000"


def test_the_first_failure_is_the_one_shown(monkeypatch, tmp_path):
    asked = []
    monkeypatch.setattr(verilator_sim, "slice_waveform_tail", lambda p, **kw: asked.append(kw) or "T")
    (tmp_path / "a.fst").write_bytes(b"x")
    failures = [{"test": "b", "message": "", "ended_at_ns": "35.0"}, {"test": "c", "message": "", "ended_at_ns": "90.0"}]
    for tests in ({"failures": failures}, {"failures": []}, None):
        asyncio.run(VerilatorSimAdapter()._preview_waveform(tmp_path, tests))
    assert asked == [{"failed_test": "b", "until_ns": "35.0"}] + 2 * [{"failed_test": None, "until_ns": None}]


def test_prune_keeps_in_progress(monkeypatch):
    monkeypatch.setattr(run_service, "MAX_STORED_RUNS", 2)
    svc = _svc()
    fin = object.__new__(ToolRunResult)
    for i in range(5):
        r = RunState(run_id=f"f{i}", tool_id="t", result=fin)
        r.ended.set()
        svc._runs[r.run_id] = r
    svc._runs["busy1"] = RunState(run_id="busy1", tool_id="t")
    svc._runs["busy2"] = RunState(run_id="busy2", tool_id="t", result=fin)  # its processes are still there
    svc._prune_runs()
    assert set(svc._runs) == {"f3", "f4", "busy1", "busy2"}


def test_log_cap_marker_and_tail():
    run = RunState(run_id="r", tool_id="t")
    n = run_service.MAX_LOG_LINES * 3
    for i in range(n):
        RunService._append_log(run, f"l{i}")
    assert run.logs[0].startswith("[... ") and run.logs[0].count("[...") == 1
    assert run.logs[-1] == f"l{n - 1}"
    assert len(run.logs) <= run_service.MAX_LOG_LINES + run_service._LOG_SLACK + 1
    kept = len(run.logs) - 1
    assert f"{n - kept} earlier" in run.logs[0]
    assert run.logs[1] == f"l{n - kept}"
