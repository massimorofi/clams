"""#491: a Ready card whose issue already has a terminal workflow must
signal, not sit silent.

Live case: issue #392's workflow completed, the card was dragged back to
Ready outside Clams, and stayed there for days — the UNIQUE guard in
``_enqueue_issue`` silently returned every sweep. Now a terminal Ready
card either gets moved to Done (issue closed / workflow done, idempotent
outbox move) or raises a persistent alert (open issue, cancelled
workflow). Genuinely new Ready cards and in-flight workflows keep today's
behaviour.
"""
from __future__ import annotations

import json

from clams.db import repo_alerts, repo_projects, repo_workflows
from clams.github.intake import run_intake


class BoardGH:
    def __init__(self, board, issues):
        self.board = board          # {number: status option}
        self.issues = issues        # {number: issue dict}

    def list_board_items(self, project_node_id):
        return dict(self.board)

    def get_issue(self, repo, number):
        return self.issues[number]


def _issue(n, state="open"):
    return {"number": n, "title": "t", "body": "", "labels": [],
            "state": state}


def _board_project(db):
    return repo_projects.upsert_project(db, "o/r", gh_project_node_id="PVT_1",
                                         status_field_id="SF",
                                         ready_option_id="RO")


def _board_moves(db):
    return [json.loads(r["payload"]) for r in db.execute(
        "SELECT payload FROM outbox WHERE kind='gh_board_move'")]


def _set_status(db, pid, number, status):
    wf = repo_workflows.find_by_issue(db, pid, number)
    repo_workflows.set_status(db, wf["workflow_id"], status)
    return wf["workflow_id"]


def test_terminal_ready_signal_closed_issue_moved_to_done(db):
    pid = _board_project(db)
    repo_workflows.create_workflow(db, pid, "github", "g", 56)
    _set_status(db, pid, 56, "done")
    gh = BoardGH({56: "Ready"}, {56: _issue(56, state="closed")})
    run_intake(db, gh, None)
    moves = _board_moves(db)
    assert [m["option_name"] for m in moves] == ["Done"]
    assert moves[0]["issue"] == 56
    assert moves[0]["project_node_id"] == "PVT_1"
    # no duplicate workflow, no alert
    assert len(repo_workflows.list_by_status(db)) == 1
    assert repo_alerts.list_open(db) == []


def test_done_move_is_idempotent_across_sweeps(db):
    pid = _board_project(db)
    repo_workflows.create_workflow(db, pid, "github", "g", 56)
    _set_status(db, pid, 56, "done")
    gh = BoardGH({56: "Ready"}, {56: _issue(56, state="closed")})
    run_intake(db, gh, None)
    run_intake(db, gh, None)
    assert len(_board_moves(db)) == 1


def test_done_workflow_with_open_issue_still_moves_card_to_done(db):
    pid = _board_project(db)
    repo_workflows.create_workflow(db, pid, "github", "g", 60)
    _set_status(db, pid, 60, "done")
    gh = BoardGH({60: "Ready"}, {60: _issue(60)})
    run_intake(db, gh, None)
    assert [m["option_name"] for m in _board_moves(db)] == ["Done"]


def test_cancelled_workflow_open_issue_raises_persistent_alert(db):
    pid = _board_project(db)
    wf_id = repo_workflows.create_workflow(db, pid, "github", "g", 57)
    _set_status(db, pid, 57, "cancelled")
    gh = BoardGH({57: "Ready"}, {57: _issue(57)})
    run_intake(db, gh, None)
    alerts = repo_alerts.list_open(db)
    assert len(alerts) == 1
    msg = alerts[0]["message"]
    # the alert names the issue and the terminal workflow
    assert "#57" in msg
    assert wf_id in msg
    assert "cancelled" in msg
    # no Done move: the issue is open, an operator must decide
    assert _board_moves(db) == []
    # re-sweeping does not spam: the alert dedupes while open
    run_intake(db, gh, None)
    assert len(repo_alerts.list_open(db)) == 1


def test_in_flight_workflow_stays_silent(db):
    """A Ready card whose workflow is still running keeps today's silent
    idempotent re-poll — no alert, no Done move."""
    pid = _board_project(db)
    repo_workflows.create_workflow(db, pid, "github", "g", 58)
    _set_status(db, pid, 58, "running")
    gh = BoardGH({58: "Ready"}, {58: _issue(58)})
    run_intake(db, gh, None)
    assert repo_alerts.list_open(db) == []
    assert _board_moves(db) == []


def test_new_ready_card_unaffected(db):
    pid = _board_project(db)
    gh = BoardGH({59: "Ready"}, {59: _issue(59)})
    assert run_intake(db, gh, None) == 1
    assert repo_workflows.find_by_issue(db, pid, 59)["status"] == "intake"
    assert [m["option_name"] for m in _board_moves(db)] == ["In progress"]
    assert repo_alerts.list_open(db) == []
