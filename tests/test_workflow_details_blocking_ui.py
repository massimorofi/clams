"""#427 — the workflow details view must show *which* task blocks the
workflow and *why*, and show nothing blocking when no task blocks.

Commit 0907168 made the API expose the blocking task and its cause
(``blocking_task_id`` + ``blocking_cause``, rendered from the gate's
structured rejection records) on the workflow details payload — the view
the details UI renders (``frontend/src/components/WorkflowDetail.tsx``
shows the blocking step id and cause in its "Blocked at step" section via
``block_reason``). This suite pins that view contract end-to-end through
``GET /api/v1/workflows/{id}``:

* a workflow blocked by a failing task carries the blocking task identifier
  and the cause text — both in the dedicated ``blocking_task_id`` /
  ``blocking_cause`` fields and in the ``block_reason`` section the details
  view renders (``step_id`` + ``cause``);
* a workflow with nothing blocking carries no blocking section at all —
  neither the dedicated fields nor ``block_reason`` — so the UI has no
  empty block to render.

The block is reached through the real event-application path
(``apply_event`` -> ``review_workflow``) with the gate's structured
rejection records, so the view is exercised with exactly the records
production persists — no hand-written payload.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from clams import contracts
from clams.api import create_app
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner import review as review_mod
from clams.planner.review import apply_event

TOKEN = "test-token"

# The gate's structured rejection records (#312 shape): criterion /
# expected / observed / evaluated_commit. The cause text the view must show
# is rendered from exactly these fields.
REJECTIONS = [
    {"criterion": "run",
     "expected": "the run command exits 0",
     "observed": "exit 3; output tail: FAILED tests/test_x.py::y",
     "evaluated_commit": "cafef00dbabe1234567890ab"},
]


@pytest.fixture()
def api_db(tmp_path):
    """One migrated DB shared by the direct repo handle and the API client."""
    path = str(tmp_path / "details.db")
    from clams.db import connect, migrate
    conn = connect(path)
    migrate(conn)
    yield conn
    conn.close()


def _workflow_detail(conn, workflow_id):
    """GET /api/v1/workflows/{id} — the view payload the details UI renders."""
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        r = c.get(f"/api/v1/workflows/{workflow_id}")
        assert r.status_code == 200
        return r.json()


def _block_via_failing_task(conn, evidence):
    """Drive one task to a gate-failed terminal state; review blocks the wf.

    max_attempts=1 makes the failed result terminal for the task and
    max_replans=0 makes the review block the workflow (replans exhausted),
    recording the blocking task + structured rejections on the workflow.
    Returns (workflow_id, task_id).
    """
    s = Settings(_env_file=None, max_attempts=1, max_replans=0)
    pid = repo_projects.upsert_project(conn, "o/r")
    wf = repo_workflows.create_workflow(conn, pid, "adhoc", "g")
    repo_workflows.set_status(conn, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["exit 3"],
             "writable": ["*.txt"], "repo": "o/r"}
    t = repo_tasks.create_task(conn, wf, 1, "gate task", "o", "a", brief,
                               max_attempts=1)
    repo_tasks.promote_ready(conn)
    row = repo_tasks.claim_for_dispatch(conn, t, 120)
    a, tok = row["attempt"], row["lease_token"]
    apply_event(conn, contracts.TaskStarted(task_id=t, attempt=a,
                                            lease_token=tok,
                                            executor_id="e1",
                                            session_ref="sess-1"),
                "m-start", s)
    apply_event(conn, contracts.TaskResult(task_id=t, attempt=a,
                                           lease_token=tok,
                                           outcome="failed",
                                           evidence=evidence,
                                           error_code="",
                                           session_ref="sess-1"),
                "m-result", s)
    return wf, t


def test_details_view_shows_blocking_task_and_cause(api_db):
    """With a blocking task the details view carries the task identifier and
    the cause text — in the dedicated fields and in the ``block_reason``
    section the UI renders as "Blocked at step"."""
    evidence = {"passed": False,
                "reason": "run check failed",
                "checks": [{"check": "run", "cmd": "pytest -q", "ok": False,
                            "exit": 3, "detail": "exit 3"}],
                "rejections": REJECTIONS}
    wf, t = _block_via_failing_task(api_db, evidence)

    detail = _workflow_detail(api_db, wf)
    assert detail["status"] == "blocked"

    # the blocking task identifier appears in the view
    assert detail["blocking_task_id"] == t
    # and the cause text, rendered from the structured rejection records
    cause = detail["blocking_cause"]
    assert "[run]" in cause
    assert "the run command exits 0" in cause          # expected
    assert "exit 3; output tail: FAILED" in cause      # observed
    assert "cafef00dbabe" in cause                     # evaluated commit

    # the section the details UI renders for a blocked workflow:
    # "Blocked at step <step_id>" + "Cause: <cause>"
    assert detail["block_reason"]["step_id"] == t
    assert "the run command exits 0" in detail["block_reason"]["cause"]


def test_details_view_has_no_blocking_section_when_nothing_blocks(api_db):
    """A running workflow (nothing blocks it) carries no blocking section:
    neither the dedicated fields nor ``block_reason`` are served, so the
    details view renders no block at all."""
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(api_db, "o/r")
    wf = repo_workflows.create_workflow(api_db, pid, "adhoc", "g")
    repo_workflows.set_status(api_db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r"}
    repo_tasks.create_task(api_db, wf, 1, "pending task", "o", "a", brief)

    detail = _workflow_detail(api_db, wf)
    assert detail["status"] == "running"
    assert "blocking_task_id" not in detail
    assert "blocking_cause" not in detail
    assert "block_reason" not in detail


def test_blocked_without_a_blocking_task_shows_no_blocking_fields(api_db):
    """A stranding with no gate result (question-expiry style) blocks the
    workflow but names no single blocking task: the view carries no
    ``blocking_task_id`` / ``blocking_cause`` — the UI shows the block
    summary via ``block_reason`` only, inventing no task and no cause."""
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(api_db, "o/r")
    wf = repo_workflows.create_workflow(api_db, pid, "adhoc", "g")
    repo_workflows.set_status(api_db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r"}
    t1 = repo_tasks.create_task(api_db, wf, 1, "done task", "o", "a", brief)
    t2 = repo_tasks.create_task(api_db, wf, 2, "stuck task", "o", "a", brief)
    for st in ("ready", "dispatched", "running", "success"):
        repo_tasks.transition(api_db, t1, st)
    repo_tasks.transition(api_db, t2, "blocked")
    review_mod.review_workflow(api_db, wf, s)

    detail = _workflow_detail(api_db, wf)
    assert detail["status"] == "blocked"
    assert "blocking_task_id" not in detail
    assert "blocking_cause" not in detail
