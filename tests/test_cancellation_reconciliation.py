"""#417 — before a task is recorded cancelled, its status is reconciled
against gate evidence: a task whose gates actually passed is not recorded
as cancelled.

The live finding this covers: task ``2f2eeece`` was recorded 'cancelled'
even though its gate reports attested the work was complete (clean
worktree, branch head commit, 17 tests passing). Reconciliation reads the
same evidence — ``task_attempts`` rows and the task's stored
``result_json`` — and records ``success`` instead of ``cancelled`` when
the gates passed.
"""
from __future__ import annotations

import pytest

from clams.db import (repo_attempts, repo_commands, repo_projects, repo_tasks,
                      repo_workflows)
from clams.planner import cancellation
from clams.planner.commands import drain_commands
from clams.planner.reconcile import apply_replanned_plan

PASSING_RESULT = {
    "outcome": "success",
    "evidence": {"checks": [
        {"cmd": "git status --short", "ok": True, "exit": 0,
         "output_tail": ""},          # worktree clean
        {"cmd": "python -m pytest -q", "ok": True, "exit": 0,
         "output_tail": "17 passed"},
    ]},
    "commit_sha": "4350365" * 5,
    "branch": "clams/branch",
}


def _setup(db, *, status="running", result_json=None):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "goal")
    task = repo_tasks.create_task(db, wf, 1, "do the thing", "objective",
                                  "acceptance", {"brief": True})
    db.execute("UPDATE tasks SET status=?, result_json=? WHERE task_id=?",
               (status, result_json, task))
    db.commit()
    return wf, task


def _record_success_attempt(db, wf, task):
    repo_attempts.record_attempt(db, task_id=task, workflow_id=wf,
                                 attempt_no=1, status="success",
                                 failure_class="", checks=[],
                                 result=PASSING_RESULT,
                                 commit_sha=PASSING_RESULT["commit_sha"])


def _status(db, task):
    return repo_tasks.get_task(db, task)["status"]


# ------------------------------------------------------- gate evidence itself

def test_no_evidence_is_not_passing(db):
    wf, task = _setup(db)
    assert cancellation.gate_evidence_passed(db, task) is False


def test_failing_gate_evidence_is_not_passing(db):
    wf, task = _setup(db, status="failed")
    repo_attempts.record_attempt(db, task_id=task, workflow_id=wf,
                                 attempt_no=1, status="failed",
                                 failure_class="gate",
                                 checks=[{"cmd": "pytest", "exit": 1,
                                          "tail": "1 failed"}])
    assert cancellation.gate_evidence_passed(db, task) is False


def test_passing_checks_in_result_json_count_as_gate_evidence(db):
    import json
    wf, task = _setup(db, result_json=json.dumps(PASSING_RESULT))
    assert cancellation.gate_evidence_passed(db, task) is True


# ------------------------------------------------------------- reconciliation

def test_task_with_passing_gate_evidence_is_not_recorded_cancelled(db):
    """(b) the acceptance criterion: a task with passing gate evidence is
    not recorded as cancelled after reconciliation."""
    wf, task = _setup(db)
    _record_success_attempt(db, wf, task)

    final = cancellation.reconcile_before_cancel(
        db, task, reason="operator thought it was stale", actor="tester")

    assert final == "success"
    assert _status(db, task) == "success"
    assert _status(db, task) != "cancelled"
    ev = db.execute("SELECT level, message FROM events WHERE scope='task' "
                    "AND ref=? ORDER BY event_id DESC", (task,)).fetchone()
    assert "not cancelled" in ev["message"]


def test_cancel_command_respects_gate_evidence(db):
    """The real cancel path: a command against a gated-success task records
    success, not cancelled."""
    wf, task = _setup(db)
    _record_success_attempt(db, wf, task)
    repo_commands.insert_command(db, "cancel", {"reason": "cleanup"},
                                 "tester", target=task)
    assert drain_commands(db) == 1
    assert _status(db, task) == "success"


def test_task_without_passing_evidence_is_still_cancelled(db):
    """The control: reconciliation must not rescue genuinely unfinished work."""
    wf, task = _setup(db, status="ready")
    repo_attempts.record_attempt(db, task_id=task, workflow_id=wf,
                                 attempt_no=1, status="ready",
                                 failure_class="gate",
                                 checks=[{"cmd": "pytest", "exit": 1,
                                          "tail": "2 failed"}])
    final = cancellation.reconcile_before_cancel(db, task, reason="dropped",
                                                 actor="tester")
    assert final == "cancelled"
    assert _status(db, task) == "cancelled"


def test_already_terminal_rows_are_never_rewritten_by_reconciliation(db):
    """A 'failed' row is terminal: reconcile_before_cancel leaves it alone
    (the replan supersede path is what flips it, and rescue covers it)."""
    wf, task = _setup(db, status="failed")
    final = cancellation.reconcile_before_cancel(db, task, reason="x",
                                                 actor="tester")
    assert final == "failed"
    assert _status(db, task) == "failed"


def test_terminal_task_is_never_rewritten(db):
    wf, task = _setup(db, status="success")
    final = cancellation.reconcile_before_cancel(db, task, reason="too late",
                                                 actor="tester")
    assert final == "success"
    assert _status(db, task) == "success"


def test_unknown_task_raises(db):
    with pytest.raises(KeyError):
        cancellation.reconcile_before_cancel(db, "no-such-task",
                                             reason="x", actor="tester")


# ------------------------------------------------------- replan supersede path

def test_replan_does_not_cancel_a_task_with_passing_gate_evidence(db):
    """The 2f2eeece case: a replan drops a 'failed' row whose gate reports
    attest completed work — reconciliation returns it to success instead of
    leaving it cancelled with committed work dangling."""
    wf, task = _setup(db, status="failed")
    _record_success_attempt(db, wf, task)

    planned = [{"title": "a brand new plan", "objective": "o",
                "acceptance": "a", "brief": {}, "depends_on": [],
                "max_attempts": 3}]
    res = apply_replanned_plan(db, wf, planned)

    assert task in res["rescued_by_gate_evidence"]
    assert task not in res["cancelled"]
    assert task not in res["superseded_terminal"]
    assert _status(db, task) == "success"


def test_replan_still_supersedes_rows_without_passing_evidence(db):
    wf, task = _setup(db, status="failed")
    repo_attempts.record_attempt(db, task_id=task, workflow_id=wf,
                                 attempt_no=1, status="failed",
                                 failure_class="gate",
                                 checks=[{"cmd": "pytest", "exit": 1,
                                          "tail": "1 failed"}])
    planned = [{"title": "a brand new plan", "objective": "o",
                "acceptance": "a", "brief": {}, "depends_on": [],
                "max_attempts": 3}]
    res = apply_replanned_plan(db, wf, planned)

    assert res["rescued_by_gate_evidence"] == []
    assert task in res["cancelled"]
    assert _status(db, task) == "cancelled"
