"""WP4: event application — fencing, idempotency, review/replan/blocked."""
from __future__ import annotations

import json

from clams import contracts
from clams.config import Settings
from clams.db import (repo_events, repo_outbox, repo_tasks, repo_workflows,
                      repo_projects)
from clams.planner.review import apply_event


def _dispatched(db, s, n_tasks=1):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "running")
    ids = []
    for i in range(1, n_tasks + 1):
        brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
                 "writable": ["*.py"], "repo": "o/r"}
        ids.append(repo_tasks.create_task(db, wf, i, f"t{i}", "o", "a", brief,
                                          max_attempts=s.max_attempts))
    repo_tasks.promote_ready(db)
    out = []
    for t in ids:
        row = repo_tasks.claim_for_dispatch(db, t, 120)
        out.append((t, row["attempt"], row["lease_token"]))
    return wf, out


def _started(db, s, t, a, tok, msg_id="m1"):
    m = contracts.TaskStarted(task_id=t, attempt=a, lease_token=tok,
                              executor_id="e1", session_ref="sess-1")
    return apply_event(db, m, msg_id, s)


def test_started_fencing_and_idempotency(db):
    s = Settings(_env_file=None)
    wf, [(t, a, tok)] = _dispatched(db, s)
    assert _started(db, s, t, a, tok) == "applied"
    assert repo_tasks.get_task(db, t)["status"] == "running"
    # same msg_id again -> dup (no state change)
    assert _started(db, s, t, a, tok, msg_id="m1") == "dup"
    # different msg_id but stale token -> fenced
    m = contracts.TaskStarted(task_id=t, attempt=a, lease_token="old",
                              executor_id="e1", session_ref="x")
    assert apply_event(db, m, "m2", s) == "fenced"


def test_result_success_completes_workflow(db):
    s = Settings(_env_file=None)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _started(db, s, t, a, tok)
    m = contracts.TaskResult(task_id=t, attempt=a, lease_token=tok,
                             outcome="success",
                             evidence={"passed": True, "checks": [
                                 {"check": "run", "cmd": "pytest tests/x.py",
                                  "exit": 0, "output_tail": "1 passed"}]},
                             commit_sha="abc", branch="clams/x",
                             session_ref="sess-1")
    assert apply_event(db, m, "m3", s) == "applied"
    assert repo_tasks.get_task(db, t)["status"] == "success"
    assert repo_workflows.get_workflow(db, wf)["status"] == "done"


def test_result_gate_fail_retries(db):
    s = Settings(_env_file=None)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _started(db, s, t, a, tok)
    m = contracts.TaskResult(task_id=t, attempt=a, lease_token=tok,
                             outcome="success",  # agent CLAIMS success...
                             evidence={"passed": False, "reason": "no commit"},
                             log_tail="claims success, gate disagrees")
    apply_event(db, m, "m4", s)
    # ...but the gate decides: back to ready for attempt 2
    assert repo_tasks.get_task(db, t)["status"] == "ready"


def test_question_flow(db):
    s = Settings(_env_file=None)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _started(db, s, t, a, tok)
    q = contracts.TaskQuestion(task_id=t, attempt=a, lease_token=tok,
                               question="which?", options=["a", "b"],
                               idempotency_key="q:t:1")
    assert apply_event(db, q, "m5", s) == "applied"
    assert repo_tasks.get_task(db, t)["status"] == "waiting_input"
    row = db.execute("SELECT * FROM questions").fetchone()
    assert row["question"] == "which?"


def test_question_with_removed_workspace_drops_dead_session(db):
    """needs-input that also deleted the bound worktree must clear the stored
    ref: resuming it would livelock on a 409 workspace-gone (claudio#256)."""
    s = Settings(_env_file=None)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _started(db, s, t, a, tok)  # row.session_ref = sess-1
    q = contracts.TaskQuestion(task_id=t, attempt=a, lease_token=tok,
                               question="which?", options=["a", "b"],
                               idempotency_key="q:t:1",
                               workspace_removed=True)
    assert apply_event(db, q, "m5b", s) == "applied"
    row = repo_tasks.get_task(db, t)
    assert row["status"] == "waiting_input"
    assert row["session_ref"] == ""
    assert json.loads(row["brief_json"]).get("session_ref") is None


def test_question_keeps_session_when_workspace_survives(db):
    """per-workflow questions keep the worktree, so the warm ref must stay."""
    s = Settings(_env_file=None)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _started(db, s, t, a, tok)
    q = contracts.TaskQuestion(task_id=t, attempt=a, lease_token=tok,
                               question="which?", options=["a", "b"],
                               idempotency_key="q:t:1")
    assert apply_event(db, q, "m5c", s) == "applied"
    assert repo_tasks.get_task(db, t)["session_ref"] == "sess-1"


def test_session_rolled_persists_ref_and_fences(db):
    """A mid-dispatch rollover must land on the row and the brief, fenced on
    the live lease — otherwise every redelivery re-picks the dead ref."""
    s = Settings(_env_file=None)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _started(db, s, t, a, tok)
    m = contracts.TaskSessionRolled(task_id=t, attempt=a, lease_token=tok,
                                    session_ref="sess-2", session_gen=2)
    assert apply_event(db, m, "m-roll", s) == "applied"
    row = repo_tasks.get_task(db, t)
    assert row["session_ref"] == "sess-2"
    brief = json.loads(row["brief_json"])
    assert brief["session_ref"] == "sess-2" and brief["session_gen"] == 2
    # stale lease -> fenced, stored ref untouched
    m2 = contracts.TaskSessionRolled(task_id=t, attempt=a, lease_token="old",
                                     session_ref="sess-3", session_gen=3)
    assert apply_event(db, m2, "m-roll2", s) == "fenced"
    assert repo_tasks.get_task(db, t)["session_ref"] == "sess-2"


def test_failure_replans_then_blocks(db):
    s = Settings(_env_file=None, max_replans=1, max_attempts=1)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _started(db, s, t, a, tok)
    m = contracts.TaskResult(task_id=t, attempt=a, lease_token=tok,
                             outcome="failed", evidence={"passed": False},
                             log_tail="boom")
    apply_event(db, m, "m6", s)
    # task failed (max_attempts=1) -> workflow review -> replan (replans=1)
    assert repo_workflows.get_workflow(db, wf)["status"] == "planning"
    # second failure -> blocked. Re-open the task for a second failure round
    # (operator-style override; the state table keeps 'failed' terminal).
    repo_workflows.set_status(db, wf, "running")
    db.execute("UPDATE tasks SET status='running' WHERE task_id=?", (t,))
    m2 = contracts.TaskResult(task_id=t, attempt=1, lease_token=tok,
                              outcome="failed", evidence={"passed": False})
    apply_event(db, m2, "m8", s)
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "blocked"
    # the block must say why: replan budget spent, naming the failing task
    # (the three claudio workflows blocked with an empty failure_reason_json)
    reason = json.loads(row["failure_reason_json"])
    assert reason["code"] == "replans_exhausted"
    assert "t1" in reason["detail"]


def test_failed_task_blocks_dependents_and_replans(db):
    """Regression (workflow 78013ea5 shape): task1 fails with dependents
    pending -> dependents blocked, workflow reaches review -> replan."""
    s = Settings(_env_file=None, max_attempts=1)
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r"}
    t1 = repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief,
                                max_attempts=1)
    t2 = repo_tasks.create_task(db, wf, 2, "t2", "o", "a", brief,
                                depends_on=[1], max_attempts=1)
    t3 = repo_tasks.create_task(db, wf, 3, "t3", "o", "a", brief,
                                depends_on=[2], max_attempts=1)
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t1, 120)
    a, tok = row["attempt"], row["lease_token"]
    _started(db, s, t1, a, tok)
    m = contracts.TaskResult(task_id=t1, attempt=a, lease_token=tok,
                             outcome="failed", evidence={"passed": False},
                             log_tail="boom")
    assert apply_event(db, m, "m20", s) == "applied"
    assert repo_tasks.get_task(db, t1)["status"] == "failed"
    assert repo_tasks.get_task(db, t2)["status"] == "blocked"
    assert repo_tasks.get_task(db, t3)["status"] == "blocked"
    # all terminal now -> review -> replan (replans < max)
    assert repo_workflows.get_workflow(db, wf)["status"] == "planning"
    msgs = [r["message"] for r in db.execute(
        "SELECT message FROM events WHERE scope='task'").fetchall()]
    assert any("dependency failed" in m2 for m2 in msgs)


def test_blocked_only_workflow_blocks_with_alert(db):
    """Question-expiry shape: blocked but no failed -> workflow blocked +
    alert, NOT a replan (a human must answer, replanning discards work)."""
    from clams.db import repo_alerts
    from clams.planner.review import review_workflow
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r"}
    t1 = repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief)
    t2 = repo_tasks.create_task(db, wf, 2, "t2", "o", "a", brief)
    for t in (t1,):
        repo_tasks.transition(db, t, "ready")
        repo_tasks.transition(db, t, "dispatched")
        repo_tasks.transition(db, t, "running")
        repo_tasks.transition(db, t, "success")
    repo_tasks.transition(db, t2, "blocked")
    review_workflow(db, wf, s)
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "blocked"
    assert repo_alerts.open_count(db) == 1
    assert row["replans"] == 0
    # stranded tasks (a human must answer) are a distinct, recorded reason
    reason = json.loads(row["failure_reason_json"])
    assert reason["code"] == "tasks_stranded"
    assert "t2" in reason["detail"]


def test_blocked_gh_comment_matches_recorded_reason(db):
    """The GitHub comment must not contradict the recorded reason: stranded
    tasks block with zero replans spent, and telling the operator to replan
    sends them down the path that discards landed work."""
    from clams import fixgate
    from clams.db import repo_outbox
    from clams.planner.review import _project_blocked
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "g", 5)
    repo_workflows.set_failure(db, wf, fixgate.FailureReason(
        code=fixgate.CODE_TASKS_STRANDED, issue_ref="#5",
        detail="[blocked] t2").to_dict())
    _project_blocked(db, wf, s)
    due = repo_outbox.claim_due(db)
    body = next(json.loads(d["payload"])["body"] for d in due
                if d["kind"] == "gh_comment")
    assert "need a human" in body and "exhausting replans" not in body


def test_review_skips_workflow_mid_planning(db):
    from clams.planner.review import review_workflow
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "planning")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r"}
    t = repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief)
    repo_tasks.transition(db, t, "ready")
    repo_tasks.transition(db, t, "dispatched")
    repo_tasks.transition(db, t, "running")
    repo_tasks.transition(db, t, "success")
    review_workflow(db, wf, s)   # must not touch a workflow mid-replan
    assert repo_workflows.get_workflow(db, wf)["status"] == "planning"


def test_executor_alive_upserts(db):
    s = Settings(_env_file=None)
    m = contracts.ExecutorAlive(executor_id="e9", capacity=2, version="2.0.0")
    assert apply_event(db, m, "m9", s) == "applied"
    row = db.execute("SELECT * FROM executors WHERE executor_id='e9'").fetchone()
    assert row["capacity"] == 2


def test_heartbeat_records_metrics_without_lease(db):
    s = Settings(_env_file=None)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _started(db, s, t, a, tok)
    before = repo_tasks.get_task(db, t)["lease_expires_at"]
    hb = contracts.TaskHeartbeat(task_id=t, attempt=a, lease_token=tok,
                                 turns_used=3, elapsed_s=60)
    assert apply_event(db, hb, "m10", s) == "applied"
    row = repo_tasks.get_task(db, t)
    assert row["lease_expires_at"] == before     # beats never touch the lease
    assert json.loads(row["heartbeat_json"])["turns_used"] == 3


def test_infra_error_result_alerts_and_preserves_attempt(db):
    s = Settings(_env_file=None)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _started(db, s, t, a, tok)
    res = contracts.TaskResult(task_id=t, attempt=a, lease_token=tok,
                               outcome="failed", evidence={},
                               error_code="claudio:unavailable")
    assert apply_event(db, res, "m11", s) == "applied"
    row = repo_tasks.get_task(db, t)
    assert row["status"] == "ready" and row["attempt"] == 0
    from clams.db import repo_alerts
    open_probes = [a["probe"] for a in repo_alerts.list_open(db)]
    assert f"infra:{t}" in open_probes


def test_stall_alerts_without_killing(db_path):
    """Alive-but-stuck: claudio healthy, session evidence frozen -> alert +
    bundle + event, lease keeps renewing, task stays running (a human
    decides cancel/retry from the evidence)."""
    from clams.bus import InMemoryBus
    from clams.db import repo_alerts, connect as _connect, migrate as _migrate
    from clams.planner.watchdog import Watchdog

    class FrozenCE:
        def health(self):
            return True
        def session_messages(self, ref, limit=200):
            return [{"role": "user", "content": "x",
                     "ts": "2026-01-01T00:00:00+00:00"}]

    _c = _connect(db_path); _migrate(_c); _c.close()
    db = _connect(db_path)
    s = Settings(_env_file=None, stall_alert_minutes=0, db_path=db_path,
                 model_server_url="")
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r"}
    t = repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief)
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t, 120)
    repo_tasks.on_started(db, t, row["attempt"], row["lease_token"], "e1", "s")
    wd = Watchdog(InMemoryBus(), None, FrozenCE(), s, disk_path=".")
    assert wd.check_liveness(db) == 0      # first observation: baseline
    assert wd.check_liveness(db) == 1      # frozen -> warn alert + bundle
    assert repo_alerts.open_count(db) == 1
    assert repo_tasks.get_task(db, t)["status"] == "running"   # NOT killed
    # idempotent: same severity does not re-alert
    assert wd.check_liveness(db) == 0


# ------------------------------------------------- merge to base on done (§13)

def _succeed(db, s, wf, t, a, tok, mid="m9"):
    _started(db, s, t, a, tok, msg_id=mid)
    m = contracts.TaskResult(task_id=t, attempt=a, lease_token=tok,
                             outcome="success",
                             evidence={"passed": True, "checks": [
                                 {"check": "run", "cmd": "pytest tests/x.py",
                                  "exit": 0, "output_tail": "1 passed"}]},
                             commit_sha="abc", branch="clams/x",
                             session_ref="sess-1")
    assert apply_event(db, m, mid + "r", s) == "applied"
    assert repo_workflows.get_workflow(db, wf)["status"] == "done"


def test_done_asks_executor_to_merge_to_base(db):
    """The planner has no git access, so 'done' can only *request* the merge."""
    s = Settings(_env_file=None)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _succeed(db, s, wf, t, a, tok)

    rows = repo_outbox.claim_due(db)
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload"])
    assert payload["stream"] == s.stream_tasks
    msg = payload["msg"]
    assert msg["type"] == "workflow.integrate"
    assert msg["workflow_id"] == wf
    assert msg["repo"] == "o/r"
    assert msg["integration_branch"] == contracts.integration_branch(wf)
    assert msg["base_ref"] == "main"


def test_done_enqueues_nothing_when_merge_disabled(db):
    s = Settings(_env_file=None, merge_to_base_on_done=False)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _succeed(db, s, wf, t, a, tok)
    assert repo_outbox.claim_due(db) == []


def test_workflow_integrated_reports_back(db):
    """The executor owns git, so a failed merge must come back as an alert —
    otherwise the workflow's work is stranded on the ref in silence."""
    from clams.db import repo_alerts
    s = Settings(_env_file=None)
    wf, [(t, a, tok)] = _dispatched(db, s)
    _started(db, s, t, a, tok)

    ok = contracts.WorkflowIntegrated(workflow_id=wf, base_ref="main",
                                      ok=True, detail="deadbeef01")
    assert apply_event(db, ok, "mi1", s) == "applied"
    assert repo_alerts.open_count(db) == 0

    bad = contracts.WorkflowIntegrated(workflow_id=wf, base_ref="main",
                                       ok=False, detail="merge conflict")
    assert apply_event(db, bad, "mi2", s) == "applied"
    assert repo_alerts.open_count(db) == 1
    assert "merge conflict" in repo_alerts.list_open(db)[0]["message"]
