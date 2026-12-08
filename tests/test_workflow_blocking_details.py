"""Workflow blocking details derived from the structured evidence-gate
rejections (#293 follow-up of #312).

A workflow blocked by a failed evidence-gate check must expose, in its
details payload (the API/UI view), *which* task/step blocks it and a cause
derived from the gate's structured rejection records — criterion, expected,
observed, evaluated commit — persisted on the workflow record. The old path
reconstructed that cause by stitching the first failing check's free-text
detail (truncated to 80 chars) into the block sentence; that
truncated-narration reconstruction is gone, and these tests pin both the new
behaviour and the absence of the old one.

The gate is the real one, driven over a real git worktree, and the block is
reached through the real event-application path (``apply_event`` ->
``review_workflow``), so the records travel the same route production uses:
gate -> task.result -> ``tasks.result_json`` -> workflow failure record ->
``GET /api/v1/workflows/{id}``.
"""
from __future__ import annotations

import inspect
import json
import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from clams import contracts, fixgate
from clams.api import create_app
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.executor.evidence import EvidenceGate
from clams.executor.worktree import WorktreeManager
from clams.planner import review as review_mod
from clams.planner.review import apply_event

TOKEN = "test-token"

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


def _git(*args, cwd):
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    """A real git repo: base commit, then one task commit touching work.txt."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)
    (ws / "work.txt").write_text("work\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "task: work", cwd=ws)
    return ws, base_sha


def _gate() -> EvidenceGate:
    return EvidenceGate(WorktreeManager("/tmp/unused-in-this-test"))


@pytest.fixture()
def api_db(tmp_path):
    """One migrated DB shared by the direct repo handle and the API client."""
    path = str(tmp_path / "blocking.db")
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


def _block_via_gate_failure(db, evidence, *, error_code="", max_attempts=1,
                            max_replans=0):
    """Drive one task to a gate-failed terminal state; review blocks the wf.

    Returns (settings, workflow_id, task_id). With max_attempts=1 the failed
    result is terminal for the task; with max_replans=0 the review blocks the
    workflow instead of replanning.
    """
    s = Settings(_env_file=None, max_attempts=max_attempts,
                 max_replans=max_replans)
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["exit 3"],
             "writable": ["*.txt"], "repo": "o/r"}
    t = repo_tasks.create_task(db, wf, 1, "gate task", "o", "a", brief,
                               max_attempts=max_attempts)
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t, 120)
    a, tok = row["attempt"], row["lease_token"]
    apply_event(db, contracts.TaskStarted(task_id=t, attempt=a,
                                          lease_token=tok, executor_id="e1",
                                          session_ref="sess-1"),
                "m-start", s)
    apply_event(db, contracts.TaskResult(task_id=t, attempt=a, lease_token=tok,
                                         outcome="failed", evidence=evidence,
                                         error_code=error_code,
                                         session_ref="sess-1"),
                "m-result", s)
    return s, wf, t


# ------------------------------------------------------- blocked-by-gate paths

def test_gate_failure_blocks_workflow_with_structured_blocking_details(api_db,
                                                                       repo):
    """The details payload names the blocking task and renders the cause from
    the gate's structured rejection records (criterion/expected/observed/
    commit), persisted on the workflow record."""
    ws, base_sha = repo
    head = _git("rev-parse", "HEAD", cwd=ws)
    ev = _gate().run(ws, {"run": ["exit 3"], "writable": ["*.txt"],
                          "forbidden": []}, base_ref=base_sha)
    assert ev["passed"] is False and ev["rejections"]

    _, wf, t = _block_via_gate_failure(api_db, ev)

    assert repo_workflows.get_workflow(api_db, wf)["status"] == "blocked"
    # persisted on the workflow record: blocking task id + structured records
    stored = json.loads(
        repo_workflows.get_workflow(api_db, wf)["failure_reason_json"])
    assert stored["blocking_task_id"] == t
    assert stored["rejections"] == ev["rejections"]

    detail = _workflow_detail(api_db, wf)
    assert detail["status"] == "blocked"
    assert detail["blocking_task_id"] == t
    cause = detail["blocking_cause"]
    run_rej = next(r for r in ev["rejections"] if r["criterion"] == "run")
    assert "[run]" in cause
    assert run_rej["expected"] in cause          # "the run command exits 0"
    assert run_rej["observed"] in cause          # command + exit + tail
    assert head[:12] in cause                    # evaluated commit
    # the structured records ride on failure_reason for machine consumers
    assert detail["failure_reason"]["rejections"] == ev["rejections"]
    assert detail["failure_reason"]["blocking_task_id"] == t
    # and the rendered banner carries the same cause
    assert "evidence gate rejected" in detail["failure_message"]


def test_env_blocked_task_strands_workflow_with_rejection_cause(api_db, repo):
    """A task blocked by a missing prerequisite (gate env failure) strands the
    workflow; the block cause is still the structured rejection, not prose."""
    ws, base_sha = repo
    missing = "clams-test-absent-binary-xyz"
    ev = _gate().run(ws, {"run": [f"{missing} --version"],
                          "writable": ["*.txt"], "forbidden": []},
                     base_ref=base_sha)
    assert ev["passed"] is False and ev["rejections"]
    assert ev["root_cause"].startswith("environment prerequisite missing")

    _, wf, t = _block_via_gate_failure(api_db, ev,
                                       error_code="gate:missing_tool")

    assert repo_tasks.get_task(api_db, t)["status"] == "blocked"
    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "blocked"
    stored = json.loads(row["failure_reason_json"])
    assert stored["code"] == fixgate.CODE_TASKS_STRANDED
    assert stored["blocking_task_id"] == t
    assert stored["rejections"] == ev["rejections"]

    detail = _workflow_detail(api_db, wf)
    assert detail["blocking_task_id"] == t
    assert missing in detail["blocking_cause"]


# ------------------------------------- no truncated-narration reconstruction

def test_cause_is_not_reconstructed_from_truncated_narration(api_db):
    """The blocking cause comes from the structured records, not from clipped
    check narration: a long ``observed`` survives whole, and the failing
    check's free-text ``detail`` never leaks into the cause."""
    long_observed = ("command 'pytest -q tests/test_big.py' exit 1; output "
                     "tail: " + "FAILED tests/test_big.py::test_cause " * 8)
    narration = "SOME EXECUTOR NARRATION " + ("x" * 300)
    evidence = {
        "passed": False,
        "reason": "run: " + narration[:1000],
        "checks": [{"check": "run", "cmd": "pytest -q", "ok": False,
                    "exit": 1, "detail": narration}],
        "rejections": [{"criterion": "run",
                        "expected": "the run command exits 0",
                        "observed": long_observed,
                        "evaluated_commit": "deadbeefcafe1234567890ab"}],
    }

    _, wf, t = _block_via_gate_failure(api_db, evidence)

    detail = _workflow_detail(api_db, wf)
    cause = detail["blocking_cause"]
    # the full structured observation is present — no 80-char clipping
    assert long_observed in cause
    assert detail["blocking_task_id"] == t
    # the check's narration fragment is not the cause of anything
    assert "SOME EXECUTOR NARRATION" not in cause
    assert "SOME EXECUTOR NARRATION" not in detail["failure_message"]


def test_no_truncated_narration_helper_remains():
    """The reconstruction path itself is gone from the planner module."""
    assert not hasattr(review_mod, "_block_detail")
    src = inspect.getsource(review_mod)
    assert "_block_detail" not in src
    # and nothing else in the module slices check detail/cmd into a sentence
    assert 'c.get("detail") or c.get("cmd")' not in src


# ------------------------------------------------------------ fallback shape

def test_stranded_without_rejections_names_task_without_invented_cause(api_db):
    """Question-expiry stranding (no gate result): the block still names the
    stranded task, but carries no blocking task id and invents no cause."""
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

    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "blocked"
    stored = json.loads(row["failure_reason_json"])
    assert stored["code"] == fixgate.CODE_TASKS_STRANDED
    assert "stuck task" in stored["detail"]
    assert "blocking_task_id" not in stored

    detail = _workflow_detail(api_db, wf)
    assert "blocking_task_id" not in detail
    assert "blocking_cause" not in detail


# --------------------------------------------------------------- wire shape

def test_failure_reason_roundtrip_keeps_blocking_fields():
    rejections = [{"criterion": "commits",
                   "expected": "at least 1 commit on the task branch vs the "
                               "baseline",
                   "observed": "0 commit(s) ahead of baseline abc123",
                   "evaluated_commit": "abc123def456"}]
    fr = fixgate.FailureReason(code=fixgate.CODE_REPLANS_EXHAUSTED,
                               detail="d", blocking_task_id="t9",
                               rejections=rejections)
    back = fixgate.FailureReason.from_dict(fr.to_dict())
    assert back.blocking_task_id == "t9"
    assert back.rejections == rejections
    assert fixgate.render_rejection_cause(back.rejections, task_ref="t9")
