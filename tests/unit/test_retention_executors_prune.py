"""Retention pass prunes stale executor registry rows (issue: dead runners
like the old "executor-2" id would otherwise sit in the registry forever —
repo_executors.prune existed but was never called)."""
from __future__ import annotations

from clams.config import Settings
from clams.db import repo_executors
from clams.db.conn import get_runtime_state, plus_s
from clams.planner.loop import PlannerLoop


class _FakePlanner:
    """Only the attributes _maybe_prune touches."""

    def __init__(self, conn, s):
        self.conn = conn
        self.s = s


def _prune(db, s):
    PlannerLoop._maybe_prune(_FakePlanner(db, s))


def _age_out(db, executor_id, days):
    db.execute("UPDATE executors SET last_seen=? WHERE executor_id=?",
               (plus_s(-days * 86400 - 60), executor_id))
    db.commit()


def _ids(db):
    return [r["executor_id"] for r in repo_executors.list_executors(db)]


def test_retention_prunes_stale_executors(db):
    s = Settings(_env_file=None)
    repo_executors.upsert_alive(db, "1.1", "v1", 1)
    repo_executors.upsert_alive(db, "ghost", "v1", 1)
    _age_out(db, "ghost", s.retention_executors_idle_days)

    _prune(db, s)

    assert _ids(db) == ["1.1"]
    assert get_runtime_state(db, "retention_last_prune")


def test_retention_keeps_runners_inside_the_window(db):
    s = Settings(_env_file=None)
    repo_executors.upsert_alive(db, "1.1", "v1", 1)
    repo_executors.upsert_alive(db, "recent", "v1", 1)
    _age_out(db, "recent", s.retention_executors_idle_days - 1)

    _prune(db, s)

    assert _ids(db) == ["1.1", "recent"]


def test_retention_gate_blocks_second_pass_same_day(db):
    s = Settings(_env_file=None)
    repo_executors.upsert_alive(db, "1.1", "v1", 1)
    _prune(db, s)                       # records retention_last_prune
    repo_executors.upsert_alive(db, "ghost", "v1", 1)
    _age_out(db, "ghost", s.retention_executors_idle_days + 1)

    _prune(db, s)                       # gated: must not delete

    assert _ids(db) == ["1.1", "ghost"]
