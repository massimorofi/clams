"""Environment-level verification failures (exit 127 / "command not found").

A gate command whose binary is absent fails identically on every retry, so
running the ladder against it is pure waste: the workflow must stop after ONE
execution, park the task on 'blocked' (the agent's work was never wrong) and
record a root cause naming the missing command and its exit code. A genuine
failure (exit 1) is not an environment failure: the task lands on 'failed' —
and when the identical check repeats on consecutive attempts the ladder
circuit-breaks there instead of spending the remaining retries.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from clams.db import repo_attempts, repo_projects, repo_tasks, repo_workflows
from clams.db.conn import connect, migrate
from clams.executor import evidence as evidence_mod
from clams.executor.evidence import EvidenceGate, environment_root_cause, \
    is_environment_failure
from clams.executor.worktree import WorktreeManager

GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "clams-test",
    "GIT_AUTHOR_EMAIL": "clams-test@invalid",
    "GIT_COMMITTER_NAME": "clams-test",
    "GIT_COMMITTER_EMAIL": "clams-test@invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "safe.directory",
    "GIT_CONFIG_VALUE_0": "*",
}

#: a name no distro ships, so the shell is guaranteed to fail on it and the
#: auto-install allowlist is guaranteed to skip it.
MISSING = "clams-definitely-not-a-real-binary"


def _git(*args, cwd):
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    """Base commit + one task commit touching only *.py, so the run command
    under test is the only thing that can fail the gate."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)
    (ws / "mod.py").write_text("x = 1\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "task: add module", cwd=ws)
    return ws, base_sha


def _gate():
    return EvidenceGate(WorktreeManager("/tmp/unused-in-this-test"))


def _run_entry(ev):
    return next(c for c in ev["checks"] if c.get("check") == "run")


def _counter_cmd(counter: str, tail: str) -> str:
    """A command that records that it ran, then does ``tail``."""
    return f"printf x >> {counter}; {tail}"


def _executions(counter: str) -> int:
    try:
        return len(open(counter).read())
    except FileNotFoundError:
        return 0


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


def _drive_ladder(conn, tid, cmd, worktree, base_sha, limit=10):
    """Replay the loop the planner actually runs: dispatch -> gate -> result,
    re-dispatching while the task is requeued. Returns (row, gate)."""
    gate = _gate()
    brief = {"run": [cmd], "writable": ["*.py"], "forbidden": []}
    last = None
    for _ in range(limit):
        row = repo_tasks.claim_for_dispatch(conn, tid, 60)
        if row is None:
            break
        ev = gate.run(worktree, brief, base_ref=base_sha)
        code = "" if ev["passed"] else evidence_mod.gate_error_code(ev)
        last = repo_tasks.on_result(
            conn, tid, row["attempt"], row["lease_token"],
            "success" if ev["passed"] else "failed", bool(ev["passed"]),
            {"outcome": "failed", "evidence": ev, "log_tail": ev["reason"],
             "branch": "", "commit_sha": ""},
            error_code=code)
        if last is None or last["status"] != "ready":
            break
    return last, gate


# --------------------------------------------------------------- detection
def test_is_environment_failure_detects_exit_127_and_phrase():
    assert is_environment_failure(127, "") is True
    assert is_environment_failure(127, "/bin/sh: 1: npm: not found") is True
    # a wrapper can print the phrase under a different code
    assert is_environment_failure(2, "make: npm: command not found") is True
    # a real test failure is not an environment failure
    assert is_environment_failure(1, "1 failed, 200 passed") is False
    assert is_environment_failure(0, "") is False


def test_environment_root_cause_names_command_and_exit_code():
    checks = [{"check": "run", "cmd": f"{MISSING} --version", "ok": False,
               "exit": 127, "env_failure": True, "missing_tool": MISSING}]
    rc = environment_root_cause(checks)
    assert rc.startswith(evidence_mod.ENV_ROOT_CAUSE_PREFIX)
    assert MISSING in rc
    assert "exit 127" in rc


def test_environment_root_cause_falls_back_to_command_name():
    """A bare path exits 127 silently on some shells: no parsed tool name."""
    checks = [{"check": "run", "cmd": "./tools/verify.sh", "ok": False,
               "exit": 127, "env_failure": True}]
    assert "verify.sh" in environment_root_cause(checks)


def test_environment_root_cause_empty_when_nothing_is_env():
    assert environment_root_cause([{"check": "run", "ok": False,
                                     "exit": 1}]) == ""


# ------------------------------------------------------------------- gate
def test_gate_marks_env_failure_and_root_cause(repo, tmp_path):
    ws, base_sha = repo
    counter = str(tmp_path / "runs")
    ev = _gate().run(ws, {"run": [_counter_cmd(counter, MISSING)],
                          "writable": ["*.py"], "forbidden": []},
                     base_ref=base_sha)
    entry = _run_entry(ev)
    assert ev["passed"] is False
    assert entry["exit"] == 127
    assert entry["env_failure"] is True
    assert entry["missing_tool"] == MISSING
    assert MISSING in ev["root_cause"] and "exit 127" in ev["root_cause"]
    assert evidence_mod.gate_error_code(ev) == evidence_mod.GATE_ENV_ERROR_CODE


def test_gate_exit_one_is_not_an_env_failure(repo, tmp_path):
    ws, base_sha = repo
    counter = str(tmp_path / "runs")
    ev = _gate().run(ws, {"run": [_counter_cmd(counter, "exit 1")],
                          "writable": ["*.py"], "forbidden": []},
                     base_ref=base_sha)
    entry = _run_entry(ev)
    assert entry["exit"] == 1
    assert "env_failure" not in entry
    assert "missing_tool" not in entry
    assert ev["root_cause"] == ""
    # generic gate code: still retryable, so the ladder keeps its budget
    assert evidence_mod.gate_error_code(ev) != evidence_mod.GATE_ENV_ERROR_CODE


# ------------------------------------------------------- the attempt ladder
def test_env_missing_command_blocks_task_after_single_execution(repo, tmp_path):
    """The acceptance case: exit 127 aborts the remaining attempts, blocks the
    task with a root cause, and the command is executed exactly once."""
    ws, base_sha = repo
    counter = str(tmp_path / "runs")
    conn = _db(tmp_path)
    wf, tid = _task(conn, max_attempts=3)

    row, _ = _drive_ladder(conn, tid, _counter_cmd(counter, MISSING),
                           ws, base_sha)

    assert row["status"] == "blocked"
    assert _executions(counter) == 1, "the missing command must not be retried"
    assert row["attempt"] == 1

    root_cause = json.loads(row["result_json"])["root_cause"]
    assert root_cause.startswith(evidence_mod.ENV_ROOT_CAUSE_PREFIX)
    assert MISSING in root_cause and "exit 127" in root_cause
    assert row["error_log"] == root_cause

    attempts = repo_attempts.get_attempts(conn, tid)
    assert [a["attempt_no"] for a in attempts] == [1]
    assert attempts[0]["status"] == "blocked"


def test_exit_one_circuit_breaks_on_identical_repeat(repo, tmp_path):
    """The control case: a genuine failure (exit 1) is not an environment
    failure — the task lands on 'failed', not 'blocked'. And because the
    identical check fails again on the next attempt, the ladder circuit-breaks
    there instead of spending the remaining retries."""
    ws, base_sha = repo
    counter = str(tmp_path / "runs")
    conn = _db(tmp_path)
    wf, tid = _task(conn, max_attempts=3)

    row, _ = _drive_ladder(conn, tid, _counter_cmd(counter, "exit 1"),
                           ws, base_sha)

    assert row["status"] == "failed"
    assert "root_cause" not in json.loads(row["result_json"])
    # the identical repeat trips the breaker at the threshold: one retry of
    # budget is never spent
    assert row["attempt"] == repo_attempts.CIRCUIT_BREAK_THRESHOLD
    assert row["attempt"] < row["max_attempts"]
    assert _executions(counter) == repo_attempts.CIRCUIT_BREAK_THRESHOLD
    assert "circuit break" in row["error_log"]


def test_env_blocked_task_is_not_revived_by_unblock_stranded(tmp_path):
    """promote_ready runs every cycle; an absent binary does not come back on
    its own, so the block must survive it."""
    conn = _db(tmp_path)
    repo_projects.upsert_project(conn, "o/r")
    wf = repo_workflows.create_workflow(conn, 1, "adhoc", "goal")
    brief = {"objective": "obj", "acceptance": "acc", "run": ["x"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
    tid = repo_tasks.create_task(conn, wf, 1, "t1", "obj", "acc", brief,
                                 max_attempts=3)
    conn.execute("UPDATE tasks SET status='ready' WHERE task_id=?", (tid,))
    row = repo_tasks.claim_for_dispatch(conn, tid, 60)
    repo_tasks.on_started(conn, tid, row["attempt"], row["lease_token"],
                          "exec1", "sess1")
    rc = (f"{evidence_mod.ENV_ROOT_CAUSE_PREFIX}: {MISSING} not found "
          f"(exit 127)")
    repo_tasks.on_result(
        conn, tid, row["attempt"], row["lease_token"], "failed", False,
        {"evidence": {"passed": False, "root_cause": rc}},
        error_code=evidence_mod.GATE_ENV_ERROR_CODE)

    assert repo_tasks.get_task(conn, tid)["status"] == "blocked"
    assert repo_tasks.unblock_stranded(conn, wf) == []
    assert repo_tasks.get_task(conn, tid)["status"] == "blocked"


def test_dependency_blocked_task_is_still_revived(tmp_path):
    """The guard must not break the cascade-block mirror it exists for."""
    conn = _db(tmp_path)
    repo_projects.upsert_project(conn, "o/r")
    wf = repo_workflows.create_workflow(conn, 1, "adhoc", "goal")
    brief = {"objective": "obj", "acceptance": "acc", "run": ["x"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
    t1 = repo_tasks.create_task(conn, wf, 1, "t1", "one", "acc", brief)
    t2 = repo_tasks.create_task(conn, wf, 2, "t2", "two", "acc", brief,
                                depends_on=[1])
    conn.execute("UPDATE tasks SET status='ready' WHERE task_id IN (?,?)",
                 (t1, t2))
    repo_tasks.transition(conn, t1, "blocked",
                           result_json=json.dumps({"root_cause": "stranded"}))
    repo_tasks.block_dependents(conn, wf)
    assert repo_tasks.get_task(conn, t2)["status"] == "blocked"

    repo_tasks.transition(conn, t1, "ready")
    repo_tasks.transition(conn, t1, "dispatched")
    repo_tasks.transition(conn, t1, "running")
    repo_tasks.transition(conn, t1, "success")
    assert repo_tasks.unblock_stranded(conn, wf) == [t2]
