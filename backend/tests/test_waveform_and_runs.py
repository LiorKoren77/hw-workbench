import asyncio
from pathlib import Path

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
    assert len(out.splitlines()) <= 2 + 3


def test_preview_runs_off_loop(monkeypatch, tmp_path):
    asyncio.run(_test_preview_runs_off_loop(monkeypatch, tmp_path))


async def _test_preview_runs_off_loop(monkeypatch, tmp_path):
    import time

    (tmp_path / "a.fst").write_bytes(b"x")
    monkeypatch.setattr(verilator_sim, "slice_waveform_tail", lambda p: (time.sleep(0.3), "T")[1])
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
    monkeypatch.setattr(verilator_sim, "slice_waveform_tail", lambda p: (time.sleep(0.3), "T")[1])
    prev = await VerilatorSimAdapter()._preview_waveform(tmp_path)
    assert "timed out" in prev.error


def _svc():
    return RunService(registry=None)  # type: ignore[arg-type]


class _Signal:
    def __init__(self, name, value):
        self.full_name, self.value, self.signal = name, value, self

    def value_at(self, _t):
        return self.value


def test_the_table_stays_small_with_any_names_and_values(monkeypatch, tmp_path):
    class Wave:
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
    assert len(table) < 17 * 4 * 210
    assert "0x8000" in table and "255" in table and "nnn..." in table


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
