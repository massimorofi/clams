"""Context write path: task.result application feeds the context store.

Drives a fake workflow through the *production* task-result application path
(``clams.planner.review.apply_event``, the same entry the planner loop uses
for every ``clams:events`` message) and asserts:

* the tier-1 ``context_events_v2`` rows for the workflow exist afterwards;
* the tier-2 capsule cache on the ``workflows`` row was refreshed;
* the table itself was created by the production path, never seeded here;
* a raising ``ContextService.record_result`` never breaks event application.
"""
from __future__ import annotations

from clams import contracts
from clams.config import Settings
from clams.context.service import ContextService
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner.review import apply_event

TABLE = "context_events_v2"


def _table_exists(db) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (TABLE,)).fetchone() is not None


def _dispatched(db, s):
    """A one-task workflow taken through intake -> dispatched, like the loop
    would have it: production repos only, no hand-written rows."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "ship it", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r"}
    t = repo_tasks.create_task(db, wf, 1, "t1", "ship it", "a", brief,
                               max_attempts=s.max_attempts)
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t, 120)
    return wf, t, row["attempt"], row["lease_token"]


def _started(db, s, t, a, tok, msg_id="m1"):
    m = contracts.TaskStarted(task_id=t, attempt=a, lease_token=tok,
                              executor_id="e1", session_ref="sess-1")
    assert apply_event(db, m, msg_id, s) == "applied"


def _result(t, a, tok, *, outcome="success", **kw):
    kw.setdefault("commit_sha", "deadbeefcafe" if outcome == "success" else "")
    evidence = {"passed": outcome == "success", "summary": "did the thing"}
    if outcome == "success":
        # a real executor records its run checks; the fix-verification gate
        # reads them to let the workflow reach 'done' (clams/fixgate.py)
        evidence["checks"] = [{"check": "run", "cmd": "echo x", "exit": 0,
                               "output_tail": "done"}]
    return contracts.TaskResult(task_id=t, attempt=a, lease_token=tok,
                                outcome=outcome, evidence=evidence,
                                branch="clams/x", changed_files=["src/a.py"],
                                log_tail="done", session_ref="sess-1", **kw)


def test_boot_path_creates_table_and_records_result(db):
    """The production apply path creates context_events_v2 (nothing seeded
    here: the fixture DB is only migrated) and records the finished task."""
    s = Settings(_env_file=None)
    assert not _table_exists(db), \
        "migrations must not create the table: the production path owns it"
    wf, t, a, tok = _dispatched(db, s)
    _started(db, s, t, a, tok)
    before = repo_workflows.get_workflow(db, wf)
    assert not (before["context_summary"] or "")
    assert int(before["context_tokens"] or 0) == 0

    assert apply_event(db, _result(t, a, tok), "m2", s) == "applied"

    # created by the production path, not seeded by this test
    assert _table_exists(db)
    rows = db.execute(
        f"SELECT kind, title, task_id FROM {TABLE} WHERE workflow_id=? "
        "ORDER BY seq", (wf,)).fetchall()
    kinds = [r["kind"] for r in rows]
    assert "change" in kinds
    assert all(r["task_id"] == t for r in rows if r["kind"] == "change")
    # success advanced the checkpoint (tier 2) ...
    after = repo_workflows.get_workflow(db, wf)
    assert after["checkpoint_sha"] == "deadbeefcafe"
    # ... and refreshed the capsule cache on the workflows row
    assert (after["context_summary"] or "") != ""
    assert int(after["context_tokens"] or 0) > 0


def test_failed_result_records_failure_event_without_checkpoint(db):
    s = Settings(_env_file=None, max_attempts=1)
    wf, t, a, tok = _dispatched(db, s)
    _started(db, s, t, a, tok)
    assert apply_event(db, _result(t, a, tok, outcome="failed"),
                       "m2", s) == "applied"
    assert _table_exists(db)
    kinds = [r["kind"] for r in db.execute(
        f"SELECT kind FROM {TABLE} WHERE workflow_id=?", (wf,)).fetchall()]
    assert "failure" in kinds and "change" not in kinds
    # a failed attempt must not move the checkpoint
    assert not (repo_workflows.get_workflow(db, wf)["checkpoint_sha"] or "")


def test_context_failure_never_breaks_event_application(db, monkeypatch):
    """Same convention as the improvements analyzer: record_result may raise
    anything; the task result still applies."""
    s = Settings(_env_file=None)
    wf, t, a, tok = _dispatched(db, s)
    _started(db, s, t, a, tok)

    def boom(self, *args, **kwargs):
        raise RuntimeError("context store on fire")

    monkeypatch.setattr(ContextService, "record_result", boom)

    assert apply_event(db, _result(t, a, tok), "m2", s) == "applied"
    # the event applied fully: task success, workflow done
    assert repo_tasks.get_task(db, t)["status"] == "success"
    assert repo_workflows.get_workflow(db, wf)["status"] == "done"


def test_fenced_result_records_no_context(db):
    """A stale-lease result is fenced: nothing was applied, so nothing is
    recorded to the context log either."""
    s = Settings(_env_file=None)
    wf, t, a, tok = _dispatched(db, s)
    _started(db, s, t, a, tok)
    stale = _result(t, a, "not-the-current-token")
    assert apply_event(db, stale, "m2", s) == "fenced"
    assert not _table_exists(db)
