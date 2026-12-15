"""Pre-dispatch already-done detector (clams.executor.pre_dispatch — #332, #431, #528).

Ported from test/pre-dispatch-already-done.test.ts (#528: the TS file is
never collected by pytest; this is the real suite for this module).

Before a task is dispatched, the detector evaluates the task's gate commands
and deliverable spec against the current worktree/HEAD and reports whether
the work is already done:

  - gate commands that already exit 0 on current HEAD => already-done (#332)
  - deliverables already implemented: expected files present, expected
    commits present in history, referenced test suites already passing (#431)
  - a fresh PASS verdict already in the gate-evidence cache (c71e8cb, #306)
    is reused with **zero gate commands executed** — no duplicate gate run

Each test builds a real git repo under tmp_path and drives
``detect_already_done`` directly, asserting on its verdict dict. The cache-hit
test uses a gate command that would FAIL if executed (``exit 1``), so
``commands_run == 0`` plus an already-done verdict proves no duplicate gate
run was issued.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from clams.executor.evidence import EvidenceGate
from clams.executor.pre_dispatch import detect_already_done
from clams.executor.reuse import EvidenceReuseCache, request_key
from clams.executor.worktree import WorktreeManager

# Hermetic git: never depend on an ambient global/system gitconfig, nor on
# git's auto-detected committer identity (there is none in a bare container,
# where `git commit` would fail while passing on a developer machine).
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "clams-test",
    "GIT_AUTHOR_EMAIL": "clams-test@invalid",
    "GIT_COMMITTER_NAME": "clams-test",
    "GIT_COMMITTER_EMAIL": "clams-test@invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(*args, cwd: Path) -> str:
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    """A real git repo: base commit -> one task commit (clean tree), like the
    reuse test fixture. Returns (worktree, base_sha, head_sha)."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)

    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)

    (ws / "feature.py").write_text("VALUE = 1\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "feat: add widget", cwd=ws)
    head_sha = _git("rev-parse", "HEAD", cwd=ws)
    return ws, base_sha, head_sha


def _seed_cache(ws: Path, brief: dict, base_ref: str, request_id: str
                ) -> EvidenceReuseCache:
    """Record a PASS verdict under the request key the detector will recompute
    — the same seeding the TS driver did through clams.executor.reuse."""
    gate = EvidenceGate(WorktreeManager(str(ws)))
    cache = EvidenceReuseCache()
    run_cmds = [str(c) for c in (brief.get("run") or [])]
    evidence = {
        "passed": True, "outcome": "passed",
        "evaluated_commit": gate.wt.head_commit(ws),
        "base_ref": base_ref,
        "changed_files_vs_base": gate.wt.changed_files(ws, base_ref),
        "checks": [{"check": "run", "cmd": c, "ok": True, "exit": 0}
                   for c in run_cmds],
    }
    cache.record(evidence, key=request_key(gate, ws, brief, base_ref,
                                           request_id=request_id))
    return cache


# ------------------------------------------------- gate commands vs HEAD (#332)

def test_pre_dispatch_gate_commands_already_passing_is_already_done(repo):
    ws, base_sha, head_sha = repo
    r = detect_already_done(ws, {"run": ["test -f feature.py",
                                         "echo CHECK_OK"]}, base_sha)
    assert r["already_done"] is True
    assert r["verdict"] == "already_done"
    assert "gate_commands_already_passing" in r["reasons"]
    assert r["gate"]["source"] == "fresh"
    assert r["gate"]["passed"] is True
    assert r["gate"]["commands_run"] == 2
    assert r["head_commit"] == head_sha


def test_pre_dispatch_gate_command_failing_on_head_is_not_done(repo):
    ws, base_sha, _ = repo
    r = detect_already_done(ws, {"run": ["echo CHECK_OK", "exit 3"]}, base_sha)
    assert r["already_done"] is False
    assert r["verdict"] == "not_done"
    assert r["gate"]["source"] == "fresh"
    assert r["gate"]["passed"] is False
    assert r["reasons"] == []


# --------------------------------------- already-implemented deliverables (#431)

def test_pre_dispatch_expected_files_present_is_already_done(repo):
    ws, base_sha, _ = repo
    # gate would fail if run: the files alone must decide
    r = detect_already_done(ws, {"run": ["exit 1"],
                                 "expected_files": ["feature.py",
                                                    "base.txt"]}, base_sha)
    assert r["already_done"] is True
    assert "expected_files_present" in r["reasons"]
    assert r["deliverables"]["files"]["satisfied"] is True
    assert r["deliverables"]["files"]["missing"] == []


def test_pre_dispatch_expected_file_missing_is_not_done(repo):
    ws, base_sha, _ = repo
    r = detect_already_done(ws, {"run": ["exit 1"],
                                 "expected_files": ["feature.py",
                                                    "never_committed.py"]},
                            base_sha)
    assert r["already_done"] is False
    assert r["deliverables"]["files"]["missing"] == ["never_committed.py"]


def test_pre_dispatch_expected_commits_present_is_already_done(repo):
    ws, base_sha, head_sha = repo
    r = detect_already_done(ws, {"run": ["exit 1"],
                                 "expected_commits": ["feat: add widget",
                                                      head_sha,
                                                      base_sha]}, base_sha)
    assert r["already_done"] is True
    assert "expected_commits_present" in r["reasons"]
    assert r["deliverables"]["commits"]["satisfied"] is True


def test_pre_dispatch_expected_commit_absent_is_not_done(repo):
    ws, base_sha, _ = repo
    r = detect_already_done(ws, {"run": ["exit 1"],
                                 "expected_commits": ["feat: never landed"]},
                            base_sha)
    assert r["already_done"] is False
    assert r["deliverables"]["commits"]["missing"] == ["feat: never landed"]


def test_pre_dispatch_expected_test_suites_passing_is_already_done(repo):
    ws, base_sha, _ = repo
    # the TS case ran `python3 -c 'pass'`; sys.executable is the hermetic
    # spelling of the same "a command that exits 0" suite here
    r = detect_already_done(
        ws, {"run": ["exit 1"],
             "expected_test_suites": ["test -f feature.py",
                                      f"{sys.executable} -c 'pass'"]},
        base_sha)
    assert r["already_done"] is True
    assert "expected_test_suites_passing" in r["reasons"]
    assert r["deliverables"]["test_suites"]["satisfied"] is True


def test_pre_dispatch_expected_test_suite_failing_is_not_done(repo):
    ws, base_sha, _ = repo
    r = detect_already_done(ws, {"run": ["exit 1"],
                                 "expected_test_suites": ["test -f feature.py",
                                                          "exit 1"]},
                            base_sha)
    assert r["already_done"] is False
    assert "exit 1" in r["deliverables"]["test_suites"]["missing"]


# ------------------------------------------- gate-evidence cache reuse (#306)

def test_pre_dispatch_cache_hit_reuses_pass_with_zero_gate_commands(repo):
    ws, base_sha, _ = repo
    brief = {"run": ["exit 1"]}  # would FAIL if the gate re-ran
    cache = _seed_cache(ws, brief, base_sha, "task-1:1")
    r = detect_already_done(ws, brief, base_sha, cache=cache,
                            request_id="task-1:1")
    assert r["already_done"] is True
    assert r["reasons"] == ["gate_evidence_cached"]
    assert r["gate"]["source"] == "cache"
    assert r["gate"]["passed"] is True
    # the proof of no duplicate gate run: zero commands executed
    assert r["gate"]["commands_run"] == 0


def test_pre_dispatch_cache_miss_runs_gate_fresh(repo):
    ws, base_sha, _ = repo
    brief = {"run": ["exit 1"]}
    # same repo, different request identity: no cache hit, gate runs fresh
    cache = _seed_cache(ws, brief, base_sha, "task-1:1")
    r = detect_already_done(ws, brief, base_sha, cache=cache,
                            request_id="task-2:1")
    assert r["already_done"] is False
    assert r["gate"]["source"] == "fresh"
    assert r["gate"]["commands_run"] == 1
