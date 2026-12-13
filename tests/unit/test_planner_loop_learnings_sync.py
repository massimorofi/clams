"""Planner loop learnings-sync cadence: cycle() calls sync_learnings on a
time-based interval (planner_learnings_sync_interval_s, default 300 s) using
the _maybe_prune runtime-state gate pattern with the planner/executor
clients, and a raising sync never propagates out of cycle()."""
from __future__ import annotations

import time

import pytest

from clams.bus import InMemoryBus
from clams.config import Settings
from clams.db.conn import get_runtime_state, set_runtime_state
from clams.improvements import ingest
from clams.planner.loop import PlannerLoop

DEFAULT_INTERVAL = 300


class FakeClient:
    def health(self):
        return True


class RecordingSync:
    """Stand-in for clams.improvements.ingest.sync_learnings."""

    def __init__(self, raises=False):
        self.calls: list[tuple] = []
        self.raises = raises

    def __call__(self, conn, clients, **kw):
        self.calls.append((conn, clients))
        if self.raises:
            raise RuntimeError("learning sync exploded")
        return {"fetched": 0, "created": 0, "duplicates": 0, "skipped": 0,
                "sources": {}, "errors": {}}


@pytest.fixture()
def loop(tmp_path):
    s = Settings(_env_file=None, db_path=str(tmp_path / "c.db"),
                 data_dir=str(tmp_path),
                 planner_cycle_s=0.01, events_block_ms=0,
                 watchdog_probe_interval_s=0, model_server_url="")
    lp = PlannerLoop(s, InMemoryBus(), FakeClient(), claudio_e=FakeClient())
    yield lp
    lp.close()


def _age_stamp(db, seconds_ago):
    # No int() truncation: the loop gate compares time.time() - float(stamp),
    # so truncating here ages the stamp by up to a full second and a
    # "just inside the interval" stamp (interval - 1) can cross the boundary
    # mid-test — the flake this avoids. The gate parses the value with
    # float(), so a fractional stamp is exactly what it expects.
    set_runtime_state(db, "learnings_sync_last",
                      str(time.time() - seconds_ago))
    db.commit()


def test_first_cycle_syncs_and_stamps(loop, monkeypatch):
    rec = RecordingSync()
    monkeypatch.setattr(ingest, "sync_learnings", rec)

    stats = loop.cycle()

    assert isinstance(stats, dict)
    assert len(rec.calls) == 1
    assert get_runtime_state(loop.conn, "learnings_sync_last")


def test_sync_not_rerun_before_interval_elapsed(loop, monkeypatch):
    rec = RecordingSync()
    monkeypatch.setattr(ingest, "sync_learnings", rec)

    loop.cycle()   # no stamp yet -> syncs
    loop.cycle()
    loop.cycle()   # seconds since stamp << 300 -> gated

    assert len(rec.calls) == 1


def test_sync_reruns_once_interval_elapsed(loop, monkeypatch):
    rec = RecordingSync()
    monkeypatch.setattr(ingest, "sync_learnings", rec)
    loop.cycle()
    assert len(rec.calls) == 1

    _age_stamp(loop.conn, DEFAULT_INTERVAL + 1)
    loop.cycle()

    assert len(rec.calls) == 2


def test_sync_not_rerun_just_inside_default_interval(loop, monkeypatch):
    rec = RecordingSync()
    monkeypatch.setattr(ingest, "sync_learnings", rec)

    _age_stamp(loop.conn, DEFAULT_INTERVAL - 1)
    loop.cycle()

    assert rec.calls == []


def test_interval_honors_planner_learnings_sync_interval_s(loop, monkeypatch):
    monkeypatch.setattr(type(loop.s), "planner_learnings_sync_interval_s",
                        60, raising=False)
    rec = RecordingSync()
    monkeypatch.setattr(ingest, "sync_learnings", rec)

    _age_stamp(loop.conn, 61)
    loop.cycle()
    assert len(rec.calls) == 1

    _age_stamp(loop.conn, 59)   # inside the 60 s cadence -> gated
    loop.cycle()
    assert len(rec.calls) == 1


def test_sync_receives_planner_and_executor_clients(loop, monkeypatch):
    rec = RecordingSync()
    monkeypatch.setattr(ingest, "sync_learnings", rec)

    loop.cycle()

    conn, clients = rec.calls[0]
    assert conn is loop.conn
    assert clients["planner"] is loop.cp
    assert clients["executor"] is loop.ce


def test_raising_sync_does_not_break_cycle(loop, monkeypatch):
    rec = RecordingSync(raises=True)
    monkeypatch.setattr(ingest, "sync_learnings", rec)

    stats = loop.cycle()   # must not propagate

    assert isinstance(stats, dict)
    assert len(rec.calls) == 1
    # the loop keeps working: a later cycle still syncs (no stamp on failure)
    stats2 = loop.cycle()
    assert isinstance(stats2, dict)
    assert len(rec.calls) == 2
