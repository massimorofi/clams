"""Unit tests for the file-contention store (clams.db.repo_contention).

The store's contract exercised here is the full record -> query -> clear
cycle over a migrated database:

* recorded paths appear in that workflow's in-flight file set;
* workflows marked completed (terminal status in ``workflows``) are
  excluded from ``in_flight_file_sets()``;
* recording the same path twice is idempotent;
* ``clear()`` removes the workflow's entry;
* the table is created on init (registered in ``conn.migrate``).

Uses the shared ``db`` fixture (tests/conftest.py): a fresh migrated DB
per test, so the store's own ``ensure_schema`` runs against the real
schema, not a hand-built one.
"""
from __future__ import annotations

from clams.db import repo_contention, repo_projects, repo_workflows


def _workflow(conn, workflow_id: str, status: str = "running") -> str:
    """A real workflows row (project included) in *status*."""
    project_id = repo_projects.upsert_project(conn, f"clams/{workflow_id}")
    repo_workflows.create_workflow(conn, project_id, "adhoc",
                                   f"goal for {workflow_id}",
                                   workflow_id=workflow_id)
    repo_workflows.set_status(conn, workflow_id, status)
    return workflow_id


def _row_count(conn) -> int:
    return conn.execute(
        f"SELECT COUNT(*) n FROM {repo_contention.TABLE}").fetchone()["n"]


def test_recorded_paths_appear_in_in_flight_file_sets(db):
    wf = _workflow(db, "wf-live")
    assert repo_contention.record_touches(db, wf,
                                          ["src/a.py", "docs/b.md"]) == 2
    assert repo_contention.in_flight_file_sets(db) == {
        wf: {"src/a.py", "docs/b.md"}}


def test_each_in_flight_workflow_gets_its_own_set(db):
    a = _workflow(db, "wf-a")
    b = _workflow(db, "wf-b")
    repo_contention.record_touches(db, a, ["shared.py", "a-only.py"])
    repo_contention.record_touches(db, b, ["shared.py"])
    assert repo_contention.in_flight_file_sets(db) == {
        a: {"shared.py", "a-only.py"},
        b: {"shared.py"},
    }


def test_completed_workflow_excluded_from_in_flight_file_sets(db):
    live = _workflow(db, "wf-live", "running")
    done = _workflow(db, "wf-done", "done")
    repo_contention.record_touches(db, live, ["live.py"])
    repo_contention.record_touches(db, done, ["done.py"])
    sets = repo_contention.in_flight_file_sets(db)
    assert sets == {live: {"live.py"}}
    assert done not in sets
    # Excluding is not deleting: the completed workflow's rows stay on the
    # table until clear() runs (the completion event owns that call).
    assert _row_count(db) == 2


def test_all_terminal_statuses_excluded(db):
    for status in repo_contention.NOT_IN_FLIGHT_STATUSES:
        wf = _workflow(db, f"wf-{status}", status)
        repo_contention.record_touches(db, wf, ["x.py"])
        assert wf not in repo_contention.in_flight_file_sets(db)


def test_non_terminal_statuses_stay_in_flight(db):
    for status in ("intake", "planning", "running", "review", "paused"):
        wf = _workflow(db, f"wf-{status}", status)
        repo_contention.record_touches(db, wf, ["x.py"])
        # earlier loop entries stay in flight too; this one must be present
        assert repo_contention.in_flight_file_sets(db)[wf] == {"x.py"}


def test_workflow_moving_terminal_mid_flight_stops_counting(db):
    wf = _workflow(db, "wf-turns", "running")
    repo_contention.record_touches(db, wf, ["x.py"])
    assert wf in repo_contention.in_flight_file_sets(db)
    repo_workflows.set_status(db, wf, "done")
    assert wf not in repo_contention.in_flight_file_sets(db)


def test_recording_same_path_twice_is_idempotent(db):
    wf = _workflow(db, "wf-idem")
    assert repo_contention.record_touches(db, wf, ["dup.py"]) == 1
    assert repo_contention.record_touches(db, wf, ["dup.py"]) == 0
    # even within one call, and mixed with a new path
    assert repo_contention.record_touches(db, wf,
                                          ["dup.py", "dup.py", "new.py"]) == 1
    assert repo_contention.in_flight_file_sets(db) == {
        wf: {"dup.py", "new.py"}}
    assert _row_count(db) == 2


def test_clear_removes_workflow_entry(db):
    a = _workflow(db, "wf-clear")
    b = _workflow(db, "wf-keep")
    repo_contention.record_touches(db, a, ["gone.py"])
    repo_contention.record_touches(db, b, ["kept.py"])
    assert repo_contention.clear(db, a) == 1
    sets = repo_contention.in_flight_file_sets(db)
    assert a not in sets
    assert sets == {b: {"kept.py"}}
    # replay-safe: clearing an absent (or already-cleared) workflow is a no-op
    assert repo_contention.clear(db, a) == 0
    assert repo_contention.clear(db, "wf-never-recorded") == 0


def test_clear_then_record_starts_a_fresh_set(db):
    wf = _workflow(db, "wf-restart")
    repo_contention.record_touches(db, wf, ["old.py"])
    repo_contention.clear(db, wf)
    repo_contention.record_touches(db, wf, ["new.py"])
    assert repo_contention.in_flight_file_sets(db) == {wf: {"new.py"}}


def test_unknown_workflow_counts_as_in_flight(db):
    # No workflows row: the store never invents a completion it did not see.
    repo_contention.record_touches(db, "wf-ghost", ["ghost.py"])
    assert repo_contention.in_flight_file_sets(db) == {"wf-ghost": {"ghost.py"}}


def test_blank_and_empty_paths_are_skipped(db):
    wf = _workflow(db, "wf-blank")
    assert repo_contention.record_touches(db, wf, ["", "   ", None]) == 0
    assert repo_contention.in_flight_file_sets(db) == {}
    # a bare string is one path, not an iterable of characters
    assert repo_contention.record_touches(db, wf, "single.py") == 1
    assert repo_contention.in_flight_file_sets(db) == {wf: {"single.py"}}


def test_ensure_schema_is_idempotent(db):
    repo_contention.ensure_schema(db)
    repo_contention.ensure_schema(db)
    assert _row_count(db) == 0


def test_migrate_creates_contention_table(db):
    # The db fixture only ran connect() + migrate(): the contention table
    # must already exist, because conn.migrate registers the store's
    # ensure_schema in its Python-side fixups (the table is created on init,
    # not lazily on first use).
    row = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (repo_contention.TABLE,)).fetchone()
    assert row is not None and row["name"] == repo_contention.TABLE
