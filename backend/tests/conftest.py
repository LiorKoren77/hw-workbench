"""For all tests: they run in one process, so none may change it for those after it."""

import resource
from pathlib import Path

import pytest

from app.services import memory_guard


def _lasting() -> tuple:
    """What a process passes on to all that it starts, and cannot take back."""
    return Path("/proc/self/oom_score_adj").read_text().strip(), resource.getrlimit(resource.RLIMIT_MEMLOCK)


@pytest.fixture(autouse=True)
def _the_process_stays_as_it_is(monkeypatch):
    # A test that starts the server starts its memory guard too; locking is for the server's process.
    monkeypatch.setattr(memory_guard, "keep_own_code", lambda: None)
    before = _lasting()
    yield
    assert _lasting() == before, "this test changed pytest's own process, and so every test after it"
