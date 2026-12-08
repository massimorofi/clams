"""Terminal workflow aggregation (#316).

A workflow may reach 'done' only when *every required task succeeded*. A
required task (a task in the workflow's current plan — superseded rows are
not required work) that ends failed or cancelled produces a failed workflow,
and a blocked required task keeps it out of 'done' as stranded work. The
offending task and its cause ride on the workflow's structured failure record
and surface through the existing details API/UI path built for blocked
workflows (``blocking_task_id`` / ``blocking_cause`` on
``GET /api/v1/workflows/{id}``).

The aggregation is driven through the real review path
(``review_workflow`` — the same entry point event application, the lease
reaper and the loop's sweep use) over a migrated DB, and the payload is read
back through the real API, exactly as the UI renders it.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from clams import contracts, fixgate
from clams.api import create_app
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner.review import review_workflow

TOKEN = "test-token"

BRIEF = {"objective": "o", "acceptance": "a", "run": ["pytest -q tests/x.py"],
         "writable": ["*.py"], "repo": "o/r"}

#: A passing gate result whose run check is concrete enough to satisfy the
#: fix-verification gate (non-vacuous command, exit 0, recorded output).
PASS_EVIDENCE = {"passed": True, "reason": "all checks ok",
                 "checks": [{"check": "run", "cmd": "pytest -q tests/x.py",
                             "ok": True, "exit": 0,
                             "output_tail": "1 passed in 0.01s"}]}

FAIL_EVIDENCE = {"passed": False, "reason": "run failed",
                 "checks": [{"check": "run", "cmd": "pytest -q tests/x.py",
                             "ok": False, "exit": 1, "detail": "boom"}],
                 "rejections": [{"criterion": "run",
                                 "expected": "the run command exits 0",
                                 "observed": "pytest -q tests/x.py exit 1",
                                 "evaluated_commit": "abc123def456aa"}]}


@pytest.fixture()
def api_db(tmp_path):
    """One migrated DB shared by the direct repo handle and the API client."""
    path = str(tmp_path / "aggregation.db")
    from clams.db import connect, migrate
    conn = connect(path)
    migrate(conn)
    yield conn
    conn.close()


def _workflow_detail(conn, workflow_id):
    """GET /api/v1/workflows/{id} — the exact payload the UI renders."""
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        r = c.get(f"/api/v1/workflows/{workflow_id}")
        assert r.status_code == 200
        return r.json()


def _running_workflow(db, *titles, max_attempts=1):
    """A running workflow with one pending task per title."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "running")
    ids = [repo_tasks.create_task(db, wf, i, title, "o", "a", BRIEF,
                                  max_attempts=max_attempts)
           for i, title in enumerate(titles, start=1)]
    return wf, ids


def _succeed(db, s, t):
    """Drive one task to 'success' through the real event path."""
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t, 120)
    a, tok = row["attempt"], row["lease_token"]
    _apply(db, contracts.TaskStarted(task_id=t, attempt=a, lease_token=tok,
                                     executor_id="e1", session_ref="sess-1"),
           f"m-start-{t}", s)
    _apply(db, contracts.TaskResult(task_id=t, attempt=a, lease_token=tok,
                                    outcome="success", evidence=PASS_EVIDENCE,
                                    error_code="", session_ref="sess-1"),
           f"m-result-{t}", s)


def _apply(db, msg, msg_id, s):
    from clams.planner.review import apply_event
    return apply_event(db, msg, msg_id, s)


def _fail_once(db, s, t):
    """One failed attempt on a task that has attempts left: back to 'ready'
    with the gate's rejection records persisted in ``result_json``."""
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t, 120)
    a, tok = row["attempt"], row["lease_token"]
    _apply(db, contracts.TaskStarted(task_id=t, attempt=a, lease_token=tok,
                                     executor_id="e1", session_ref="sess-1"),
           f"m-start-{t}", s)
    _apply(db, contracts.TaskResult(task_id=t, attempt=a, lease_token=tok,
                                    outcome="failed", evidence=FAIL_EVIDENCE,
                                    error_code="", session_ref="sess-1"),
           f"m-result-{t}", s)


# ------------------------------------------------- (a) blocked required task

def test_blocked_required_task_does_not_end_done(api_db):
    """A workflow whose required task is blocked never reaches 'done': the
    stranded-work rule (blocked needs a human, not a close-out) holds."""
    s = Settings(_env_file=None, max_replans=0)
    wf, (t1, t2) = _running_workflow(api_db, "ship it", "verify it")
    _succeed(api_db, s, t1)
    repo_tasks.transition(api_db, t2, "blocked")
    review_workflow(api_db, wf, s)

    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "blocked"
    assert row["status"] != "done"
    detail = _workflow_detail(api_db, wf)
    assert detail["status"] == "blocked"


# ---------------------------------------------- (b) cancelled required task

def test_cancelled_required_task_ends_failed_with_task_and_cause(api_db):
    """Success + a cancelled required task is a failed workflow — not 'done'
    (planned work was not delivered) and not a replan (cancellation is
    deliberate). The details payload names the offending task and carries the
    cause through the blocking-details fields."""
    s = Settings(_env_file=None, max_replans=3)
    wf, (t1, t2) = _running_workflow(api_db, "ship it", "verify it")
    _succeed(api_db, s, t1)
    repo_tasks.promote_ready(api_db)
    repo_tasks.transition(api_db, t2, "cancelled")
    review_workflow(api_db, wf, s)

    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "failed"
    assert row["replans"] == 0  # no replan budget spent: terminal as it stands
    stored = json.loads(row["failure_reason_json"])
    assert stored["code"] == fixgate.CODE_REQUIRED_TASK_CANCELLED
    assert stored["blocking_task_id"] == t2

    detail = _workflow_detail(api_db, wf)
    assert detail["status"] == "failed"
    assert detail["blocking_task_id"] == t2
    assert "verify it" in detail["blocking_cause"]
    assert t2 in detail["blocking_cause"]
    assert detail["failure_reason"]["code"] == fixgate.CODE_REQUIRED_TASK_CANCELLED
    assert "required_task_cancelled" in detail["failure_message"]


def test_cancelled_required_task_cause_uses_structured_rejections(api_db):
    """When the cancelled task carries gate rejection records (a failed
    attempt, then an operator cancel), the cause is rendered from those
    structured records through the task-2 path, not from prose."""
    s = Settings(_env_file=None, max_replans=3)
    wf, (t1, t2) = _running_workflow(api_db, "ship it", "verify it",
                                     max_attempts=2)
    _succeed(api_db, s, t1)
    _fail_once(api_db, s, t2)
    assert repo_tasks.get_task(api_db, t2)["status"] == "ready"
    repo_tasks.transition(api_db, t2, "cancelled")
    review_workflow(api_db, wf, s)

    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "failed"
    stored = json.loads(row["failure_reason_json"])
    assert stored["blocking_task_id"] == t2
    assert stored["rejections"] == FAIL_EVIDENCE["rejections"]

    detail = _workflow_detail(api_db, wf)
    assert detail["blocking_task_id"] == t2
    cause = detail["blocking_cause"]
    assert "[run]" in cause
    assert "the run command exits 0" in cause
    assert "pytest -q tests/x.py exit 1" in cause
    assert "abc123def456" in cause  # evaluated commit, first 12 chars


def test_all_required_tasks_cancelled_reads_cancelled_not_failed(api_db):
    """Wholesale abandonment keeps its own terminal state: with no successes
    to contradict, an all-cancelled workflow is 'cancelled', not 'failed'."""
    s = Settings(_env_file=None, max_replans=3)
    wf, (t1, t2) = _running_workflow(api_db, "ship it", "verify it")
    repo_tasks.promote_ready(api_db)
    for t in (t1, t2):
        repo_tasks.transition(api_db, t, "cancelled")
    review_workflow(api_db, wf, s)

    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "cancelled"
    assert row["status"] not in ("done", "failed")


def test_superseded_cancelled_row_does_not_fail_the_workflow(api_db):
    """A cancelled row the current plan no longer contains is not required
    work (reconcile_plan rewrites superseded failures to 'cancelled'): it
    must not poison the outcome of the plan that replaced it."""
    s = Settings(_env_file=None, max_replans=0)
    wf, (t1, t2) = _running_workflow(api_db, "ship it", "old approach")
    _succeed(api_db, s, t1)
    repo_tasks.promote_ready(api_db)
    repo_tasks.transition(api_db, t2, "cancelled")
    # the replan that dropped 'old approach' from the plan in force
    repo_workflows.set_plan_json(api_db, wf, {"tasks": [
        {"title": "ship it", "objective": "o", "acceptance": "a",
         "brief": BRIEF, "depends_on": [], "max_attempts": 1}]})
    review_workflow(api_db, wf, s)

    assert repo_workflows.get_workflow(api_db, wf)["status"] == "done"


# ------------------------------------------------ (c) all required succeeded

def test_all_required_tasks_succeeded_ends_done(api_db):
    """The happy path: every required task succeeded and the fix-verification
    gate is satisfied -> 'done', with no failure record served."""
    s = Settings(_env_file=None, max_replans=3)
    wf, (t1, t2) = _running_workflow(api_db, "ship it", "verify it")
    _succeed(api_db, s, t1)
    _succeed(api_db, s, t2)  # last result triggers the real review

    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "done"
    assert row["failure_reason_json"] in (None, "")

    detail = _workflow_detail(api_db, wf)
    assert detail["status"] == "done"
    assert "failure_reason" not in detail
    assert "blocking_task_id" not in detail
