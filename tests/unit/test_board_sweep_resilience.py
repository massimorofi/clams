"""#408: one failing issue fetch must not abort the whole board sweep.

The #392 incident: a typo'd repo name made every card's REST fetch 404 and
aborted the sweep mid-board, so a Ready card was never picked up and the
only trace was a repeating planner WARNING. The sweep now isolates each
card's fetch error: the bad card is skipped, the remaining cards and the
other projects are still processed, and the failures are aggregated into
the sweep result — which still feeds the consecutive-failure alerting so a
persistently broken board eventually disables its project loudly.
"""
from __future__ import annotations

from clams.db import repo_events, repo_projects, repo_runtime, repo_workflows
from clams.github.intake import run_intake


class FetchFailGH:
    """Board double whose ``get_issue`` raises for the configured numbers."""

    def __init__(self, boards, issues, fail_numbers=()):
        self.boards = boards            # {node: {number: status option}}
        self.issues = issues            # {number: issue dict}
        self.fail = set(fail_numbers)

    def list_board_items(self, project_node_id):
        return dict(self.boards.get(project_node_id, {}))

    def get_issue(self, repo, number):
        if number in self.fail:
            raise RuntimeError(f"HTTP 404: issue {number} not found in {repo}")
        return self.issues[number]


def _issue(n, title="do it"):
    return {"number": n, "title": title, "body": "", "labels": []}


def _board_project(db, repo="o/r", node="PVT_1"):
    return repo_projects.upsert_project(db, repo, gh_project_node_id=node,
                                         status_field_id="SF",
                                         ready_option_id="RO")


def _project_alerts(db):
    return [r for r in repo_events.tail_events(db, 0)
            if r["scope"] == "project"]


def test_board_sweep_fetch_error_isolation_does_not_abort_sweep(db):
    _board_project(db)
    gh = FetchFailGH({"PVT_1": {1: "Ready", 2: "Ready", 3: "Ready"}},
                     {1: _issue(1), 2: _issue(2), 3: _issue(3)},
                     fail_numbers={2})
    run_intake(db, gh, None)
    # the healthy cards around the bad one were still enqueued
    assert repo_workflows.find_by_issue(db, 1, 1) is not None
    assert repo_workflows.find_by_issue(db, 1, 3) is not None
    # the failing card was skipped, not fatal
    assert repo_workflows.find_by_issue(db, 1, 2) is None
    # the aggregated failure still counts as one sweep failure
    assert repo_runtime.get_board_sweep_failures(db, "o/r") == 1


def test_other_projects_still_swept_after_a_card_failure(db):
    _board_project(db, repo="o/r", node="PVT_1")
    _board_project(db, repo="o/other", node="PVT_2")
    gh = FetchFailGH({"PVT_1": {1: "Ready"}, "PVT_2": {42: "Ready"}},
                     {1: _issue(1), 42: _issue(42)}, fail_numbers={1})
    run_intake(db, gh, None)
    other_pid = repo_projects.get_project(db, "o/other")["project_id"]
    assert repo_workflows.find_by_issue(db, other_pid, 42) is not None


def test_repeated_partial_failures_trip_alerting(db):
    """Aggregated per-card failures feed the N-consecutive-failure path:
    a board where every fetch fails ends in a disabled project and a
    persistent alert naming the failed cards."""
    _board_project(db)
    gh = FetchFailGH({"PVT_1": {7: "Ready", 8: "Ready"}},
                     {8: _issue(8)}, fail_numbers={7})
    run_intake(db, gh, None)
    run_intake(db, gh, None)
    assert repo_projects.get_project(db, "o/r")["enabled"]
    run_intake(db, gh, None)
    assert not repo_projects.get_project(db, "o/r")["enabled"]
    alerts = _project_alerts(db)
    assert len(alerts) == 1
    assert "3 consecutive failures" in alerts[0]["message"]
    assert "#7" in alerts[0]["message"]      # the failed card is named


def test_clean_sweep_resets_partial_failure_counter(db):
    _board_project(db)
    broken = FetchFailGH({"PVT_1": {1: "Ready", 2: "Ready"}},
                         {1: _issue(1)}, fail_numbers={2})
    run_intake(db, broken, None)
    assert repo_runtime.get_board_sweep_failures(db, "o/r") == 1
    clean = FetchFailGH({"PVT_1": {1: "Ready"}}, {1: _issue(1)})
    run_intake(db, clean, None)
    assert repo_runtime.get_board_sweep_failures(db, "o/r") == 0
