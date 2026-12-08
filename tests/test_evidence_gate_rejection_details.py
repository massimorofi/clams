"""Structured rejection records from the evidence gate (issue #312).

The gate used to explain a rejection only as free text (``reason``), so a
downstream consumer that needed to branch on *why* had to parse prose. Every
rejection now carries a structured record per failed criterion — criterion
identifier, expected evidence, observed evidence, and the commit the gate
evaluated — and the record rides inside the evidence dict, so it is persisted
verbatim into ``tasks.result_json`` by the planner's ``task.result`` handler.

These tests drive the real gate over a real git worktree and cover each
rejection path (failing run command, no commit, out-of-scope changes, dirty
tree), the passing case (no rejection records), and the persistence round-trip
through the task-state writer.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.executor.evidence import EvidenceGate, rejection_records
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


def _assert_records_shaped(rejections: list[dict]) -> None:
    """Every rejection record carries all four fields, non-empty."""
    assert rejections, "a rejected gate must produce at least one record"
    for r in rejections:
        assert r["criterion"], r
        assert r["expected"], r
        assert r["observed"], r
        assert r["evaluated_commit"], r


# ------------------------------------------------------------- rejection paths

def test_failing_run_command_rejection_is_structured(repo):
    ws, base_sha = repo
    head = _git("rev-parse", "HEAD", cwd=ws)
    brief = {"run": ["exit 3"], "writable": ["*.txt"], "forbidden": []}

    ev = _gate().run(ws, brief, base_ref=base_sha)

    assert ev["passed"] is False
    _assert_records_shaped(ev["rejections"])
    run_rej = [r for r in ev["rejections"] if r["criterion"] == "run"]
    assert run_rej, "the failing run command must yield a 'run' record"
    assert "exit 3" in run_rej[0]["observed"]
    assert "exits 0" in run_rej[0]["expected"]
    # the gate evaluated the worktree's HEAD commit
    assert all(r["evaluated_commit"] == head for r in ev["rejections"])
    # the free-text reason stays for backward compatibility
    assert "run" in ev["reason"]


def test_no_commit_rejection_reports_count_and_baseline(tmp_path):
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)
    brief = {"run": ["echo ok"], "writable": ["*.txt"], "forbidden": []}

    ev = _gate().run(ws, brief, base_ref=base_sha)

    assert ev["passed"] is False
    _assert_records_shaped(ev["rejections"])
    commits_rej = [r for r in ev["rejections"] if r["criterion"] == "commits"]
    assert commits_rej
    assert "0 commit(s) ahead" in commits_rej[0]["observed"]
    assert base_sha in commits_rej[0]["observed"]
    assert commits_rej[0]["evaluated_commit"] == base_sha


def test_scope_rejection_names_the_offending_files(repo):
    ws, base_sha = repo
    # work.txt is committed but outside the writable globs
    brief = {"run": ["echo ok"], "writable": ["other.txt"], "forbidden": []}

    ev = _gate().run(ws, brief, base_ref=base_sha)

    assert ev["passed"] is False
    _assert_records_shaped(ev["rejections"])
    scope_rej = [r for r in ev["rejections"] if r["criterion"] == "scope"]
    assert scope_rej
    assert "work.txt" in scope_rej[0]["observed"]
    assert "writable" in scope_rej[0]["expected"]


def test_dirty_tree_rejection_observes_uncommitted_changes(repo):
    ws, base_sha = repo
    (ws / "work.txt").write_text("uncommitted edit\n")
    brief = {"run": ["echo ok"], "writable": ["*.txt"], "forbidden": []}

    ev = _gate().run(ws, brief, base_ref=base_sha)

    assert ev["passed"] is False
    _assert_records_shaped(ev["rejections"])
    tree_rej = [r for r in ev["rejections"] if r["criterion"] == "clean_tree"]
    assert tree_rej
    assert "work.txt" in tree_rej[0]["observed"]


def test_missing_run_commands_criterion_is_named():
    # no worktree needed: the check fails before any command runs
    brief = {"run": [], "writable": ["*.py"], "forbidden": []}
    ev = _gate().run("/nonexistent-worktree-unused", brief, base_ref="HEAD")

    assert ev["passed"] is False
    criteria = [r["criterion"] for r in ev["rejections"]]
    assert "run_commands" in criteria
    for r in ev["rejections"]:
        assert r["criterion"] and r["expected"] and r["observed"]


# ------------------------------------------------------------- passing / empty

def test_passing_gate_produces_no_rejection_records(repo):
    ws, base_sha = repo
    brief = {"run": ["echo ok"], "writable": ["*.txt"], "forbidden": []}

    ev = _gate().run(ws, brief, base_ref=base_sha)

    assert ev["passed"] is True, ev["reason"]
    assert ev["rejections"] == []


def test_rejection_records_empty_for_all_passing_checks():
    checks = [{"check": "run", "cmd": "pytest -q", "exit": 0, "ok": True},
              {"check": "commits", "count": 2, "ok": True},
              {"check": "scope", "ok": True},
              {"check": "clean_tree", "ok": True}]
    assert rejection_records(checks, "abc123") == []


def test_rejection_records_skip_malformed_entries():
    checks = ["not-a-dict", {"check": "run", "ok": True},
              {"check": "scope", "ok": False, "violations": ["x.py"]}]
    recs = rejection_records(checks, "deadbeef")
    assert len(recs) == 1
    assert recs[0]["criterion"] == "scope"
    assert "x.py" in recs[0]["observed"]
    assert recs[0]["evaluated_commit"] == "deadbeef"


# ------------------------------------------------------------------ persistence

def test_rejections_persist_with_task_state(db, repo):
    """The record reaches ``tasks.result_json`` the way the planner writes it.

    planner/review.py stores ``{"evidence": msg.evidence, ...}`` verbatim via
    ``repo_tasks.on_result``; a downstream consumer must be able to read the
    structured rejections back off the task row without re-running the gate.
    """
    ws, base_sha = repo
    ev = _gate().run(ws, {"run": ["exit 1"], "writable": ["*.txt"],
                          "forbidden": []}, base_ref=base_sha)
    assert ev["passed"] is False and ev["rejections"]

    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "goal")
    repo_workflows.set_status(db, wf, "running")
    tid = repo_tasks.create_task(db, wf, 0, "gate task", "objective",
                                 "acceptance", {"run": ["exit 1"]})
    repo_tasks.promote_ready(db)
    claimed = repo_tasks.claim_for_dispatch(db, tid, 60)
    assert claimed is not None
    started = repo_tasks.on_started(db, tid, claimed["attempt"],
                                    claimed["lease_token"], "exec-1", "sess-1")
    assert started is not None
    row = repo_tasks.on_result(
        db, tid, claimed["attempt"], claimed["lease_token"],
        "failure", False,
        {"outcome": "failure", "evidence": ev, "session_ref": "sess-1"})
    assert row is not None, "on_result was fenced"

    stored = json.loads(row["result_json"])
    persisted = stored["evidence"]["rejections"]
    _assert_records_shaped(persisted)
    assert persisted == ev["rejections"]
