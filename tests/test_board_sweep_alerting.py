"""Board-sweep failure alerting: consecutive-failure counter per project.

A board-linked project whose sweep keeps throwing must not fail silently
in the planner logs forever: after N consecutive failures (default 3,
configurable) the project is disabled and a persistent alert event lands in
the events log (the same store the UI timeline / SSE tail reads). A
successful sweep resets the counter.
"""
from __future__ import annotations

from types import SimpleNamespace

from clams.db import repo_events, repo_projects, repo_runtime
from clams.github.intake import (FAILURE_THRESHOLD_ENV, run_intake)

REPO = "o/r"
FAIL_MSG = "graphql 503: board fetch exploded"


class FlakyBoardGH:
    """Minimal gh double: the board sweep either raises or returns an empty
    board (a successful sweep)."""

    def __init__(self, fail: bool = True):
        self.fail = fail

    def list_board_items(self, project_node_id):
        if self.fail:
            raise RuntimeError(FAIL_MSG)
        return {}


def _board_project(db):
    repo_projects.upsert_project(db, REPO, gh_project_node_id="PVT_1")


def _alert_events(conn):
    return [r for r in repo_events.tail_events(conn, 0)
            if r["scope"] == "project"]


def _enabled(conn):
    return bool(repo_projects.get_project(conn, REPO)["enabled"])


def test_two_consecutive_failures_do_not_alert(db):
    _board_project(db)
    gh = FlakyBoardGH(fail=True)
    run_intake(db, gh, None)
    run_intake(db, gh, None)
    assert repo_runtime.get_board_sweep_failures(db, REPO) == 2
    assert _alert_events(db) == []
    assert _enabled(db)


def test_third_consecutive_failure_disables_and_records_alert(db):
    _board_project(db)
    gh = FlakyBoardGH(fail=True)
    run_intake(db, gh, None)
    run_intake(db, gh, None)
    run_intake(db, gh, None)

    assert not _enabled(db)
    alerts = _alert_events(db)
    assert len(alerts) == 1
    ev = alerts[0]
    assert ev["level"] == "error"
    assert ev["ref"] == REPO
    # the event names the project and carries the failure reason + count
    assert REPO in ev["message"]
    assert FAIL_MSG in ev["message"]
    assert "3 consecutive failures" in ev["message"]

    import json
    data = json.loads(ev["data"])
    assert data["repo"] == REPO
    assert data["reason"] == FAIL_MSG
    assert data["consecutive_failures"] == 3


def test_success_between_failures_resets_counter(db):
    _board_project(db)
    failing = FlakyBoardGH(fail=True)
    ok = FlakyBoardGH(fail=False)
    run_intake(db, failing, None)
    run_intake(db, failing, None)
    assert repo_runtime.get_board_sweep_failures(db, REPO) == 2
    run_intake(db, ok, None)
    assert repo_runtime.get_board_sweep_failures(db, REPO) == 0
    # two more failures after the reset must not reach the threshold
    run_intake(db, failing, None)
    run_intake(db, failing, None)
    assert _alert_events(db) == []
    assert _enabled(db)
    assert repo_runtime.get_board_sweep_failures(db, REPO) == 2


def test_alert_event_retrievable_like_other_persistent_events(db):
    """The alert rides the same events store / retrieval path (tail_events,
    ordered by event_id) as every other persistent event."""
    _board_project(db)
    repo_events.append_event(db, "system", "runtime", "info", "baseline event")
    gh = FlakyBoardGH(fail=True)
    for _ in range(3):
        run_intake(db, gh, None)

    events = repo_events.tail_events(db, 0)
    messages = [e["message"] for e in events]
    assert "baseline event" in messages
    alert = next(e for e in events if e["scope"] == "project")
    # ordered after the pre-existing event, same tail_events query
    assert messages.index(alert["message"]) > messages.index("baseline event")
    assert alert["event_id"] > 0
    assert repo_events.max_event_id(db) >= alert["event_id"]


def test_threshold_configurable_via_settings(db):
    _board_project(db)
    gh = FlakyBoardGH(fail=True)
    settings = SimpleNamespace(board_sweep_failure_threshold=2)
    run_intake(db, gh, settings)
    assert _alert_events(db) == []
    assert _enabled(db)
    run_intake(db, gh, settings)
    assert not _enabled(db)
    assert len(_alert_events(db)) == 1


def test_threshold_configurable_via_env(db, monkeypatch):
    _board_project(db)
    monkeypatch.setenv(FAILURE_THRESHOLD_ENV, "1")
    run_intake(db, FlakyBoardGH(fail=True), None)
    assert not _enabled(db)
    assert len(_alert_events(db)) == 1


def test_counter_persists_across_sweeps_and_resets_after_alert(db):
    """Counter lives in the persistent state store (runtime_state), and is
    cleared once the alert fires so a re-enabled project starts fresh."""
    _board_project(db)
    gh = FlakyBoardGH(fail=True)
    run_intake(db, gh, None)
    assert repo_runtime.get_board_sweep_failures(db, REPO) == 1
    run_intake(db, gh, None)
    assert repo_runtime.get_board_sweep_failures(db, REPO) == 2
    run_intake(db, gh, None)
    # alert fired -> counter reset for a clean slate on re-enable
    assert repo_runtime.get_board_sweep_failures(db, REPO) == 0
    # a disabled project is skipped by later sweeps (no extra alerts)
    run_intake(db, gh, None)
    assert len(_alert_events(db)) == 1
