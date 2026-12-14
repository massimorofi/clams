"""Pre-dispatch gate check <-> gate-evidence reuse cache (#306 wiring).

The pre-dispatch detector must consult the *same* gate-evidence reuse cache
the existing gate path uses (c71e8cb, ``clams.executor.reuse``) instead of
evaluating independently:

  * a pre-populated PASS entry is served by ``detect_already_done`` with the
    gate evaluator provably never invoked (mock call-count assertions on the
    gate's own ``_exec`` and ``run``), and
  * a PASS verdict the detector computes by running the brief's gate
    commands is written back into the cache under the same request key the
    gate path uses, so ``gate_with_reuse`` finds it and skips its own gate
    run (again proven with zero-command call-count assertions).

Real git fixture with a hermetic git identity, same pattern as
tests/unit/test_pre_dispatch_already_done.py.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from clams.executor.evidence import EvidenceGate
from clams.executor.pre_dispatch import detect_already_done
from clams.executor.reuse import (
    EvidenceReuseCache, gate_with_reuse, request_key)
from clams.executor.worktree import WorktreeManager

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
    """base commit -> one task commit (clean tree).
    Returns (worktree, base_sha, head_sha)."""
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


def _gate(ws: Path) -> EvidenceGate:
    gate = EvidenceGate(WorktreeManager(str(ws)))
    # spy on both evaluator entry points: the per-command executor the
    # detector uses and the full gate run the gate path uses
    gate._exec = mock.Mock(wraps=gate._exec)
    gate.run = mock.Mock(wraps=gate.run)
    return gate


def _seed_pass(cache: EvidenceReuseCache, gate: EvidenceGate, ws: Path,
               brief: dict, base_ref: str, request_id: str) -> str:
    """Record a PASS verdict under the request key the detector and the gate
    path both recompute — the same seeding as the reuse suite."""
    run_cmds = [str(c) for c in (brief.get("run") or [])]
    evidence = {
        "passed": True, "outcome": "passed",
        "evaluated_commit": gate.wt.head_commit(ws),
        "base_ref": base_ref,
        "changed_files_vs_base": gate.wt.changed_files(ws, base_ref),
        "checks": [{"check": "run", "cmd": c, "ok": True, "exit": 0}
                   for c in run_cmds],
    }
    key = request_key(gate, ws, brief, base_ref, request_id=request_id)
    assert cache.record(evidence, key=key) == key
    return key


# ---------------------------------------------------------------------------
# (a) cache hit: served by the detector with the gate evaluator not invoked
# ---------------------------------------------------------------------------

def test_cache_hit_is_returned_by_pre_dispatch_without_invoking_the_gate(repo):
    ws, base_sha, head_sha = repo
    # the run command would FAIL if the gate re-evaluated: only a genuine
    # cache hit can report already_done here
    brief = {"run": ["exit 1"]}
    gate = _gate(ws)
    cache = EvidenceReuseCache()
    rid = "task-9:1"
    _seed_pass(cache, gate, ws, brief, base_sha, rid)

    r = detect_already_done(ws, brief, base_sha, gate=gate, cache=cache,
                            request_id=rid)

    assert r["already_done"] is True
    assert r["verdict"] == "already_done"
    assert r["reasons"] == ["gate_evidence_cached"]
    assert r["gate"]["source"] == "cache"
    assert r["gate"]["passed"] is True
    assert r["gate"]["commands_run"] == 0
    assert r["head_commit"] == head_sha
    # the evaluator was provably never invoked
    gate._exec.assert_not_called()
    gate.run.assert_not_called()
    assert gate._exec.call_count == 0
    assert gate.run.call_count == 0


# ---------------------------------------------------------------------------
# (b) write-back: a detector-computed PASS is in the cache under the key the
#     existing gate path uses, and that path serves it with zero commands
# ---------------------------------------------------------------------------

def test_pre_dispatch_pass_is_written_back_under_the_gate_path_key(repo):
    ws, base_sha, head_sha = repo
    brief = {"run": ["echo CHECK_OK"]}
    gate = _gate(ws)
    cache = EvidenceReuseCache()
    rid = "task-9:1"

    r = detect_already_done(ws, brief, base_sha, gate=gate, cache=cache,
                            request_id=rid)
    assert r["already_done"] is True
    assert "gate_commands_already_passing" in r["reasons"]
    assert r["gate"]["source"] == "fresh"
    assert gate._exec.call_count == 1  # the detector ran the command once

    # the verdict is in the reuse cache under the request key the gate path
    # recomputes (same key function, same serialization)
    key = request_key(gate, ws, brief, base_sha, request_id=rid)
    assert key
    entry = cache.lookup_key(key)
    assert entry is not None
    assert entry["passed"] is True
    assert entry["outcome"] == "passed"
    assert entry["evaluated_commit"] == head_sha
    assert [c["cmd"] for c in entry["checks"]] == ["echo CHECK_OK"]

    # and the existing gate path's lookup finds it: gate_with_reuse serves
    # the cached pass with zero further gate commands
    evidence = gate_with_reuse(gate, ws, brief, base_sha, cache,
                               request_id=rid)
    assert evidence["reused"] is True
    assert evidence["passed"] is True
    assert evidence["evaluated_commit"] == head_sha
    gate._exec.assert_called_once()  # still exactly the detector's one call
    gate.run.assert_not_called()     # the gate itself never ran


def test_failing_gate_verdict_is_not_written_back(repo):
    ws, base_sha, _ = repo
    brief = {"run": ["exit 1"]}
    gate = _gate(ws)
    cache = EvidenceReuseCache()

    r = detect_already_done(ws, brief, base_sha, gate=gate, cache=cache,
                            request_id="task-9:1")
    assert r["already_done"] is False
    # fail-closed: a non-passing verdict never enters the reuse cache
    assert len(cache) == 0
    key = request_key(gate, ws, brief, base_sha, request_id="task-9:1")
    assert cache.lookup_key(key) is None
