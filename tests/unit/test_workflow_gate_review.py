"""The fix-verification gate wired into the review path (issue #201/#290).

'done' is written in exactly one place — clams/planner/review.py — and the
gate runs there first. These tests drive the real event-application path
(apply_event -> review_workflow) and assert the whole failure contract:
status 'failed', the structured reason persisted, an error event, an
operator alert, and NO replan (the work is finished; the verification is
what is missing).
"""
from __future__ import annotations

import json

from clams import contracts
from clams.config import Settings
from clams.db import (repo_alerts, repo_events, repo_projects, repo_tasks,
                      repo_workflows)
from clams.fixgate import (CODE_FIX_VERIFICATION_MISSING,
                           CODE_FIX_VERIFICATION_REJECTED)
from clams.planner.review import apply_event, review_workflow

REAL_CHECK = {"check": "run", "cmd": "pytest tests/test_issue_201.py",
              "exit": 0, "output_tail": "1 passed in 0.4s"}
VACUOUS_CHECK = {"check": "run", "cmd": "grep -rq foo src/", "exit": 0,
                 "output_tail": "src/a.py: foo"}


def _dispatched(db, s, issue=201):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "fix the bug",
                                        gh_issue_number=issue)
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["pytest"],
             "writable": ["*.py"], "repo": "o/r"}
    t = repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief,
                               max_attempts=s.max_attempts)
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t, 120)
    tok, a = row["lease_token"], row["attempt"]
    m = contracts.TaskStarted(task_id=t, attempt=a, lease_token=tok,
                              executor_id="e1", session_ref="sess-1")
    apply_event(db, m, "m-start", s)
    return wf, t, a, tok


def _result(db, s, t, a, tok, evidence, mid="m-res", sess="sess-1"):
    m = contracts.TaskResult(task_id=t, attempt=a, lease_token=tok,
                             outcome="success", evidence=evidence,
                             commit_sha="abc", branch="clams/x",
                             session_ref=sess)
    assert apply_event(db, m, mid, s) == "applied"


def test_gate_rejects_success_without_fix_evidence(db):
    s = Settings(_env_file=None)
    wf, t, a, tok = _dispatched(db, s)
    _result(db, s, t, a, tok, {"passed": True})
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "failed"
    # the task itself succeeded — it is the workflow-level verification that
    # is missing, so no replan is attempted
    assert repo_tasks.get_task(db, t)["status"] == "success"
    assert row["replans"] == 0
    failure = json.loads(row["failure_reason_json"])
    assert failure["code"] == CODE_FIX_VERIFICATION_MISSING
    assert failure["issue_ref"] == "#201"
    assert "regression_test" in failure["missing"]
    # error event carries the rendered reason + structured payload
    ev = db.execute("SELECT * FROM events WHERE scope='workflow' AND ref=? "
                    "AND level='error'", (wf,)).fetchone()
    assert ev is not None
    assert CODE_FIX_VERIFICATION_MISSING in ev["message"]
    assert json.loads(ev["data"])["code"] == CODE_FIX_VERIFICATION_MISSING
    # operator alert
    assert any(CODE_FIX_VERIFICATION_MISSING in al["message"]
               for al in repo_alerts.list_open(db))


def test_gate_rejects_vacuous_only_evidence(db):
    s = Settings(_env_file=None)
    wf, t, a, tok = _dispatched(db, s)
    _result(db, s, t, a, tok, {"passed": True, "checks": [VACUOUS_CHECK]})
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "failed"
    failure = json.loads(row["failure_reason_json"])
    assert failure["code"] == CODE_FIX_VERIFICATION_REJECTED
    assert failure["rejected"][0]["reference"] == "grep -rq foo src/"


def test_gate_accepts_real_verification(db):
    s = Settings(_env_file=None)
    wf, t, a, tok = _dispatched(db, s)
    _result(db, s, t, a, tok, {"passed": True, "checks": [REAL_CHECK]})
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "done"
    assert row["failure_reason_json"] is None


def test_gate_cleared_when_a_later_review_passes(db):
    """A gate-failed workflow stays re-reviewable: once real evidence lands,
    'done' must also clear the stale failure reason."""
    s = Settings(_env_file=None)
    wf, t, a, tok = _dispatched(db, s)
    _result(db, s, t, a, tok, {"passed": True})
    assert repo_workflows.get_workflow(db, wf)["status"] == "failed"
    # operator re-tasks: workflow back to running, a verification task lands
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "verify", "acceptance": "a", "run": ["pytest"],
             "writable": ["*.py"], "repo": "o/r"}
    t2 = repo_tasks.create_task(db, wf, 2, "verify", "o", "a", brief,
                                max_attempts=s.max_attempts)
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t2, 120)
    m = contracts.TaskStarted(task_id=t2, attempt=row["attempt"],
                              lease_token=row["lease_token"],
                              executor_id="e1", session_ref="sess-2")
    apply_event(db, m, "m-start2", s)
    _result(db, s, t2, row["attempt"], row["lease_token"],
            {"passed": True, "checks": [REAL_CHECK]}, mid="m-res2",
            sess="sess-2")
    wf_row = repo_workflows.get_workflow(db, wf)
    assert wf_row["status"] == "done"
    assert wf_row["failure_reason_json"] is None


def test_gate_failure_does_not_enqueue_integration(db):
    """'failed' must not ask the executor to merge: only verified work lands."""
    s = Settings(_env_file=None, merge_to_base_on_done=True)
    wf, t, a, tok = _dispatched(db, s)
    _result(db, s, t, a, tok, {"passed": True})
    from clams.db import repo_outbox
    assert repo_outbox.claim_due(db) == []
