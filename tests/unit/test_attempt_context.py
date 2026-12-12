"""Retry attempt context: when the retry ladder creates a new attempt after a
gate failure, the new attempt's dispatch context carries the prior attempt's
structured failure reasons — WHICH check failed and WHY — so the next attempt
can act on them instead of rediscovering the failure.

Proves the whole path: a failed gate result -> the task_attempts row keeps the
check name and reason (failed_checks) -> cumulative_retry_summary renders them
-> the attempt-2 brief's prior_failure block carries them -> the rendered
executor prompt shows them under *Previous failure*.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from clams import commands, contracts
from clams.db import (repo_attempts, repo_outbox, repo_projects, repo_tasks,
                      repo_workflows)
from clams.db.conn import connect, migrate
from clams.planner.dispatch import dispatch_ready

RUN_CMD = "pytest -q tests/test_gate.py"
RUN_MSG = "FAILED tests/test_gate.py::test_carries_reason - assert 1 == 0"
SCOPE_MSG = "wrote outside writable paths: src/evil.py"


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


def _failed_gate_result():
    """A gate verdict with two failed checks, each with a known reason:
    a run check (command + failing output line) and a scope check whose
    failure message lives in ``detail``."""
    return {
        "evidence": {"ok": False, "checks": [
            {"check": "run", "cmd": RUN_CMD, "ok": False, "exit": 1,
             "output_tail": f"collected 1 item\n{RUN_MSG}"},
            {"check": "scope", "ok": False, "detail": SCOPE_MSG},
        ]},
        "branch": "task/t/a1", "commit_sha": "e" * 40,
        "log_tail": "attempt 1 ended with gate failures",
    }


def _settings():
    # dispatch_ready only reads these two; the outbox is the only publish
    # path, so the bus is never touched (same contract as the attempt-history
    # tests).
    return SimpleNamespace(lease_dispatch_s=60, stream_tasks="tasks")


def _fail_current_attempt(conn, tid, result):
    row = repo_tasks.get_task(conn, tid)
    return repo_tasks.on_result(conn, tid, row["attempt"], row["lease_token"],
                                 "failed", False, result)


# ------------------------------------------------------- structured record
def test_failed_checks_keep_check_name_and_reason():
    checks = repo_attempts.failed_checks(_failed_gate_result())
    by_name = {c["check"]: c for c in checks}
    assert by_name["run"]["cmd"] == RUN_CMD
    assert by_name["run"]["exit"] == 1
    assert RUN_MSG in by_name["run"]["tail"]
    assert by_name["scope"]["detail"] == SCOPE_MSG


# ------------------------------------------------- retry ladder end-to-end
def test_retry_attempt_context_carries_prior_failure_reasons(tmp_path):
    conn = _db(tmp_path)
    _, tid = _task(conn)
    s = _settings()

    dispatch_ready(conn, None, s)                       # attempt 1
    first = json.loads(repo_outbox.claim_due(conn)[0]["payload"])["msg"]
    assert first["attempt"] == 1
    assert not first["brief"].get("prior_failure")      # nothing to carry yet

    assert _fail_current_attempt(conn, tid, _failed_gate_result()) is not None
    dispatch_ready(conn, None, s)                       # ladder: attempt 2
    second = json.loads(repo_outbox.claim_due(conn)[0]["payload"])["msg"]
    assert second["attempt"] == 2

    ctx = second["brief"]["prior_failure"]
    assert "attempt 1" in ctx
    # which check failed and why: both check names and both messages
    assert "run" in ctx and RUN_CMD in ctx and RUN_MSG in ctx
    assert "scope" in ctx and SCOPE_MSG in ctx

    # and the reasons reach the executor prompt of the new attempt
    prompt = commands.build_task_prompt(conn,
                                        contracts.Brief(**second["brief"]))
    assert "### Previous failure" in prompt
    assert RUN_MSG in prompt and SCOPE_MSG in prompt


def test_cumulative_context_carries_every_prior_reason(tmp_path):
    conn = _db(tmp_path)
    _, tid = _task(conn, max_attempts=3)
    s = _settings()

    dispatch_ready(conn, None, s)                       # attempt 1
    repo_outbox.claim_due(conn)
    scope_only = {"evidence": {"ok": False, "checks": [
        {"check": "scope", "ok": False, "detail": SCOPE_MSG}]},
        "branch": "b1", "commit_sha": "a" * 40, "log_tail": "x"}
    assert _fail_current_attempt(conn, tid, scope_only) is not None

    dispatch_ready(conn, None, s)                       # attempt 2
    repo_outbox.claim_due(conn)
    run_only = {"evidence": {"ok": False, "checks": [
        {"check": "run", "cmd": RUN_CMD, "ok": False, "exit": 1,
         "output_tail": RUN_MSG}]},
        "branch": "b2", "commit_sha": "b" * 40, "log_tail": "y"}
    assert _fail_current_attempt(conn, tid, run_only) is not None

    dispatch_ready(conn, None, s)                       # attempt 3
    third = json.loads(repo_outbox.claim_due(conn)[0]["payload"])["msg"]
    assert third["attempt"] == 3
    ctx = third["brief"]["prior_failure"]
    assert "attempt 1" in ctx and SCOPE_MSG in ctx      # scope reason kept
    assert "attempt 2" in ctx and RUN_MSG in ctx        # run reason added
