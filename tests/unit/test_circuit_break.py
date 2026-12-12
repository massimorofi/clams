"""Circuit break: when the identical check fails on consecutive attempts, the
retry ladder stops early instead of consuming the remaining retries.

The ladder exists because a retry can fix a flaky or agent-correctable failure.
It is pure budget burn when the *same* check — same name, same command, same
exit code, same gate reason — fails identically again: the next run of an
identical failure says nothing the previous one didn't. The state machine must
therefore park the task on a terminal 'failed' state as soon as the repeat
reaches ``repo_attempts.CIRCUIT_BREAK_THRESHOLD`` consecutive attempts, with
the remaining attempts never scheduled.

Driven through the real scheduling path (dispatch_ready -> outbox -> on_result)
so "no further attempts scheduled" is proven at the scheduler, not just on the
task row.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from clams.db import (
    repo_attempts,
    repo_outbox,
    repo_projects,
    repo_tasks,
    repo_workflows,
)
from clams.db.conn import connect, migrate
from clams.planner.dispatch import dispatch_ready

RUN_CMD = "pytest -q tests/test_gate.py"


def _db(tmp_path):
    conn = connect(str(tmp_path / "t.db"))
    migrate(conn)
    return conn


def _task(conn, max_attempts=3):
    repo_projects.upsert_project(conn, "o/r")
    wf = repo_workflows.create_workflow(conn, 1, "adhoc", "goal")
    brief = {"objective": "obj", "acceptance": "acc", "run": ["pytest -q"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
    tid = repo_tasks.create_task(conn, wf, 1, "t1", "obj", "acc", brief,
                                 max_attempts=max_attempts)
    conn.execute("UPDATE tasks SET status='ready' WHERE task_id=?", (tid,))
    return wf, tid


def _settings():
    # dispatch_ready only reads these two; the outbox is the only publish
    # path, so the bus is never touched (same contract as the attempt-context
    # tests).
    return SimpleNamespace(lease_dispatch_s=60, stream_tasks="tasks")


def _run_check_failure(tail):
    """A gate verdict whose single failed check is the run check. `tail` is
    the failing output line — it may reword itself between attempts without
    making the failed check a different one."""
    return {
        "evidence": {"ok": False, "checks": [
            {"check": "run", "cmd": RUN_CMD, "ok": False, "exit": 1,
             "output_tail": f"collected 1 item\nFAILED {tail}"}]},
        "branch": "task/t/a", "commit_sha": "e" * 40,
        "log_tail": "attempt ended with gate failures",
    }


def _scope_check_failure(detail):
    return {
        "evidence": {"ok": False, "checks": [
            {"check": "scope", "ok": False, "detail": detail}]},
        "branch": "task/t/a", "commit_sha": "e" * 40,
        "log_tail": "attempt ended with scope failure",
    }


def _fail_current_attempt(conn, tid, result):
    row = repo_tasks.get_task(conn, tid)
    return repo_tasks.on_result(conn, tid, row["attempt"], row["lease_token"],
                                 "failed", False, result)


def _dispatch_and_drain(conn):
    """Run one scheduler pass and drain the outbox, returning the dispatched
    message payload (or None when the scheduler published nothing)."""
    dispatch_ready(conn, None, _settings())
    due = repo_outbox.claim_due(conn)
    return json.loads(due[0]["payload"])["msg"] if due else None


# ------------------------------------------------------- circuit break trips
def test_identical_check_repeat_circuit_breaks_ladder_early(tmp_path):
    conn = _db(tmp_path)
    _, tid = _task(conn, max_attempts=3)

    # attempt 1: the run check fails -> the ladder retries, budget intact
    first = _dispatch_and_drain(conn)
    assert first is not None and first["attempt"] == 1
    row = _fail_current_attempt(conn, tid, _run_check_failure("test_a - 1 == 0"))
    assert row["status"] == "ready"

    # attempt 2: the IDENTICAL check fails again (only the output line
    # reworded) -> threshold reached: terminal 'failed', not another retry
    second = _dispatch_and_drain(conn)
    assert second is not None and second["attempt"] == 2
    row = _fail_current_attempt(conn, tid, _run_check_failure("test_b - 2 == 0"))
    assert row["status"] == "failed"

    # failed *fast*: one attempt of budget was never spent
    assert row["attempt"] == 2 and row["attempt"] < row["max_attempts"]
    assert "circuit break" in row["error_log"]
    assert "run" in row["error_log"]
    assert "2 consecutive" in row["error_log"]
    cb = json.loads(row["result_json"])["circuit_break"]
    assert cb["streak"] == repo_attempts.CIRCUIT_BREAK_THRESHOLD

    # no further attempt is scheduled: the scheduler publishes nothing and
    # the task can no longer be claimed
    assert _dispatch_and_drain(conn) is None
    assert repo_tasks.claim_for_dispatch(conn, tid, 60) is None

    # the attempt history records both failures, the second as the terminal
    # circuit-broken one
    rows = repo_attempts.get_attempts(conn, tid)
    assert [r["attempt_no"] for r in rows] == [1, 2]
    assert rows[0]["status"] == "ready"
    assert rows[1]["status"] == "failed"


# ------------------------------------------------------ breaker stays closed
def test_different_check_failure_keeps_the_ladder_running(tmp_path):
    conn = _db(tmp_path)
    _, tid = _task(conn, max_attempts=3)

    assert _dispatch_and_drain(conn) is not None
    assert _fail_current_attempt(conn, tid, _run_check_failure("test_a")) is not None

    assert _dispatch_and_drain(conn) is not None
    row = _fail_current_attempt(
        conn, tid, _scope_check_failure("wrote outside writable paths: src/x.py"))
    # a different check failed: not a repeat, the retry budget still applies
    assert row["status"] == "ready"
    assert row["attempt"] == 2


def test_non_consecutive_repeat_does_not_trip(tmp_path):
    conn = _db(tmp_path)
    _, tid = _task(conn, max_attempts=4)

    assert _dispatch_and_drain(conn) is not None
    assert _fail_current_attempt(conn, tid, _run_check_failure("test_a")) is not None
    assert _dispatch_and_drain(conn) is not None
    assert _fail_current_attempt(
        conn, tid, _scope_check_failure("wrote outside writable paths: src/x.py")
    ) is not None

    # the run check fails again, but NOT consecutively with its first failure:
    # the streak restarts, so the ladder keeps its remaining attempts
    assert _dispatch_and_drain(conn) is not None
    row = _fail_current_attempt(conn, tid, _run_check_failure("test_c"))
    assert row["status"] == "ready"
    assert row["attempt"] == 3


# ------------------------------------------------------------- signature unit
def test_failure_signature_identity():
    run = repo_attempts.failed_checks(_run_check_failure("test_a - 1 == 0"))
    same_check_other_output = repo_attempts.failed_checks(
        _run_check_failure("test_z - 99 == 0"))
    other_cmd = repo_attempts.failed_checks({
        "evidence": {"ok": False, "checks": [
            {"check": "run", "cmd": "pytest -q other.py", "ok": False,
             "exit": 1, "output_tail": "FAILED test_a"}]}})
    scope = repo_attempts.failed_checks(
        _scope_check_failure("wrote outside writable paths: src/x.py"))

    sig = repo_attempts.failure_signature(run)
    assert sig == repo_attempts.failure_signature(same_check_other_output)
    assert sig != repo_attempts.failure_signature(other_cmd)   # different cmd
    assert sig != repo_attempts.failure_signature(scope)       # different check
    assert repo_attempts.failure_signature([]) == ""           # exec error


def test_streak_counts_only_most_recent_identical_failures(tmp_path):
    conn = _db(tmp_path)
    wf, tid = _task(conn)
    run = repo_attempts.failed_checks(_run_check_failure("test_a"))
    run_sig = repo_attempts.failure_signature(run)
    scope = repo_attempts.failed_checks(
        _scope_check_failure("wrote outside writable paths: src/x.py"))

    def record(n, checks, status="failed"):
        repo_attempts.record_attempt(conn, task_id=tid, workflow_id=wf,
                                      attempt_no=n, status=status,
                                      failure_class="gate", checks=checks)

    assert repo_attempts.identical_failure_streak(conn, tid, run_sig) == 0
    record(1, scope)
    record(2, run)
    record(3, run)
    # the two run failures are the most recent attempts: streak of 2
    assert repo_attempts.identical_failure_streak(conn, tid, run_sig) == 2
    # a different failure (or a success) on top restarts the streak
    record(4, scope)
    assert repo_attempts.identical_failure_streak(conn, tid, run_sig) == 0
    record(5, [], status="success")
    assert repo_attempts.identical_failure_streak(conn, tid, run_sig) == 0
