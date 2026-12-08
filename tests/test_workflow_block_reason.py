"""block_reason on the workflow record: where and why a run blocked.

When a workflow transitions to 'blocked', the blocking step id and the
failure cause are persisted on the workflow record as ``block_reason``
(``{"step_id": ..., "cause": ...}``), and the workflow detail returned to
operators and analysts (``GET /api/v1/workflows/{id}``) carries it. These
tests drive the real blocked transition (``review_workflow`` over a
stranded task) and pin both the persisted column and the API projection,
plus the legacy fallback that derives the field from the structured
failure reason for rows that blocked before the column existed.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner import review as review_mod

TOKEN = "test-token"


@pytest.fixture(autouse=True)
def no_planner_call(monkeypatch):
    """These tests pin the block reason, not the suggestion: stub the Planner
    call (now fired at the blocked transition) at its seam so no test ever
    reaches the network."""
    from clams.planner import suggestion as suggest_mod
    monkeypatch.setattr(suggest_mod, "resolve_client",
                        lambda settings, explicit=None: None)


@pytest.fixture()
def api_db(tmp_path):
    """One migrated DB shared by the direct repo handle and the API client."""
    path = str(tmp_path / "block_reason.db")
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


def _strand_one_task(db):
    """A workflow whose second task is blocked; review blocks the workflow.

    Returns (workflow_id, blocked_task_id). t1 succeeds, t2 ends 'blocked'
    (question-expiry shape: no gate result), so every task is terminal and
    ``review_workflow`` takes the stranded -> blocked branch.
    """
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r"}
    t1 = repo_tasks.create_task(db, wf, 1, "done task", "o", "a", brief)
    t2 = repo_tasks.create_task(db, wf, 2, "stuck task", "o", "a", brief)
    for st in ("ready", "dispatched", "running", "success"):
        repo_tasks.transition(db, t1, st)
    repo_tasks.transition(db, t2, "blocked")
    review_mod.review_workflow(db, wf, s)
    return wf, t2


def test_blocked_transition_persists_block_reason_on_the_record(api_db):
    """The blocked transition writes {step_id, cause} onto the workflow row."""
    wf, t2 = _strand_one_task(api_db)
    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "blocked"
    stored = json.loads(row["block_reason_json"])
    assert stored["step_id"] == t2
    assert stored["cause"].strip()
    assert "stuck task" in stored["cause"]


def test_blocked_workflow_detail_exposes_block_reason(api_db):
    """The workflow detail carries block_reason with a non-empty step id
    and cause."""
    wf, t2 = _strand_one_task(api_db)
    detail = _workflow_detail(api_db, wf)
    assert detail["status"] == "blocked"
    assert "block_reason" in detail
    assert detail["block_reason"]["step_id"] == t2
    assert detail["block_reason"]["step_id"]
    assert detail["block_reason"]["cause"].strip()
    # the raw column is never served
    assert "block_reason_json" not in detail


def test_non_blocked_workflow_detail_has_no_block_reason(api_db):
    """A running workflow carries no block_reason, and the raw column is
    dropped from the projection."""
    pid = repo_projects.upsert_project(api_db, "o/r")
    wf = repo_workflows.create_workflow(api_db, pid, "adhoc", "g")
    repo_workflows.set_status(api_db, wf, "running")
    detail = _workflow_detail(api_db, wf)
    assert "block_reason" not in detail
    assert "block_reason_json" not in detail


def test_legacy_blocked_row_derives_block_reason_from_failure(api_db):
    """A row that blocked before the column existed: block_reason is derived
    from the structured failure reason, never invented."""
    pid = repo_projects.upsert_project(api_db, "o/r")
    wf = repo_workflows.create_workflow(api_db, pid, "adhoc", "g")
    repo_workflows.set_status(api_db, wf, "blocked")
    repo_workflows.set_failure(api_db, wf, {
        "code": "tasks_stranded", "detail": "task t-9 needs attention",
        "blocking_task_id": "t-9"})
    detail = _workflow_detail(api_db, wf)
    assert detail["block_reason"] == {
        "step_id": "t-9", "cause": "task t-9 needs attention"}


def test_set_block_reason_roundtrip_and_clear(api_db):
    """The repo helper stores {step_id, cause} and clears on None."""
    pid = repo_projects.upsert_project(api_db, "o/r")
    wf = repo_workflows.create_workflow(api_db, pid, "adhoc", "g")
    repo_workflows.set_block_reason(api_db, wf, "step-1", "boom")
    assert json.loads(
        repo_workflows.get_workflow(api_db, wf)["block_reason_json"]) == {
        "step_id": "step-1", "cause": "boom"}
    repo_workflows.set_block_reason(api_db, wf, None, None)
    assert repo_workflows.get_workflow(api_db, wf)["block_reason_json"] is None
