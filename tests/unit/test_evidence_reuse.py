"""Gate-evidence reuse cache (clams executor.reuse).

A passing gate verdict is deterministic for its inputs, so a repeat request
over the same evaluated commit + gate-input fingerprint (base ref, changed
file set, provisioned toolchain state, run commands) must be served from the
cache with **zero gate commands executed**, and the task is complete on that
cached pass. Any single fingerprint component changing forces a fresh run,
and non-passing prior evidence (code / environment / inconclusive) is never
reused.

The repo fixture is a real git tree (same hermetic-git pattern as
test_evidence_checkpoint.py) and command execution is counted by wrapping the
gate's own ``_exec``, so "zero gate commands" is proven at the level where
commands would actually run.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from clams.executor.evidence import EvidenceGate
from clams.executor.reuse import (
    EvidenceReuseCache, gate_with_reuse, head_has_passing_evidence,
    is_reusable, key_from_evidence, reuse_key, toolchain_state_from_evidence)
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
    """base commit -> intermediate commit -> task commit (clean tree)."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)

    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)

    (ws / "earlier.md").write_text("earlier\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "earlier", cwd=ws)
    base2_sha = _git("rev-parse", "HEAD", cwd=ws)

    (ws / "this_task.py").write_text("VALUE = 1\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "this task", cwd=ws)
    head_sha = _git("rev-parse", "HEAD", cwd=ws)

    return ws, base_sha, base2_sha, head_sha


def _brief(**over) -> dict:
    brief = {"run": ["echo CHECK_OK"], "writable": ["*"], "forbidden": []}
    brief.update(over)
    return brief


def _gate() -> EvidenceGate:
    return EvidenceGate(WorktreeManager("/tmp/unused-in-this-test"))


def _counting(gate: EvidenceGate) -> list:
    """Wrap the gate's own command executor; returns the list of executed
    commands — the proof of how many gate commands a request ran."""
    executed: list[str] = []
    orig = gate._exec

    def counting(cmd: str, worktree: Path):
        executed.append(cmd)
        return orig(cmd, worktree)

    gate._exec = counting
    return executed


# ---------------------------------------------------------------------------
# cache hit skips command execution
# ---------------------------------------------------------------------------

def test_second_identical_request_is_served_from_cache_with_zero_commands(repo):
    ws, base_sha, _, head_sha = repo
    gate, cache = _gate(), EvidenceReuseCache()
    executed = _counting(gate)

    first = gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    assert first["passed"] is True
    assert executed == ["echo CHECK_OK"]

    second = gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    # zero additional gate commands executed for the repeat request
    assert executed == ["echo CHECK_OK"]
    assert second["reused"] is True
    assert second["passed"] is True
    assert second["outcome"] == "passed"
    assert second["evaluated_commit"] == head_sha
    # the cached verdict is the same verdict, not a re-derived one
    assert second["checks"] == first["checks"]
    assert second["reuse_key"] == key_from_evidence(first)


def test_reused_evidence_is_a_copy(repo):
    """Mutating a served verdict must not corrupt the cached entry."""
    ws, base_sha, _, _ = repo
    gate, cache = _gate(), EvidenceReuseCache()
    _counting(gate)
    gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    served = gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    served["checks"] = []
    again = gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    assert again["checks"]  # cache entry untouched


def test_head_with_matching_passing_evidence_is_complete(repo):
    """A task whose current HEAD already has matching PASS evidence is
    complete without running any gate command."""
    ws, base_sha, _, head_sha = repo
    gate, cache = _gate(), EvidenceReuseCache()
    executed = _counting(gate)
    ev = gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    changed = ev["changed_files_vs_base"]
    assert head_has_passing_evidence(cache, commit_sha=head_sha,
                                     base_ref=base_sha,
                                     changed_files=changed,
                                     run_commands=["echo CHECK_OK"])
    assert not head_has_passing_evidence(cache, commit_sha=head_sha,
                                         base_ref=base_sha,
                                         changed_files=changed + ["x.py"],
                                         run_commands=["echo CHECK_OK"])


# ---------------------------------------------------------------------------
# invalidation: any single fingerprint component change forces a fresh run
# ---------------------------------------------------------------------------

def test_new_commit_invalidates(repo):
    ws, base_sha, _, _ = repo
    gate, cache = _gate(), EvidenceReuseCache()
    executed = _counting(gate)
    gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    assert executed == ["echo CHECK_OK"]

    (ws / "more.py").write_text("VALUE = 2\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "more work", cwd=ws)

    ev = gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    assert "reused" not in ev
    assert executed == ["echo CHECK_OK", "echo CHECK_OK"]  # fresh run


def test_base_ref_change_invalidates(repo):
    ws, base_sha, base2_sha, _ = repo
    gate, cache = _gate(), EvidenceReuseCache()
    executed = _counting(gate)
    gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    assert executed == ["echo CHECK_OK"]

    ev = gate_with_reuse(gate, ws, _brief(), base2_sha, cache)
    assert "reused" not in ev
    assert executed == ["echo CHECK_OK", "echo CHECK_OK"]
    # and the original request still hits its own entry
    hit = gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    assert hit["reused"] is True
    assert executed == ["echo CHECK_OK", "echo CHECK_OK"]


def test_changed_file_set_change_invalidates(repo):
    """Same HEAD and base ref, but the changed-file set the request sees
    differs: the fingerprint changes and the gate must run again."""
    ws, base_sha, _, _ = repo
    gate, cache = _gate(), EvidenceReuseCache()
    executed = _counting(gate)
    gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    assert executed == ["echo CHECK_OK"]

    orig = gate.wt.changed_files
    gate.wt.changed_files = lambda path, base_ref: (
        orig(path, base_ref) + ["extra.py"])
    ev = gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    assert "reused" not in ev
    assert executed == ["echo CHECK_OK", "echo CHECK_OK"]


def test_toolchain_state_change_invalidates(repo):
    ws, base_sha, _, _ = repo
    gate, cache = _gate(), EvidenceReuseCache()
    executed = _counting(gate)
    gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    assert executed == ["echo CHECK_OK"]

    # the same request in an environment whose provisioned toolchain state
    # differs must not reuse the old verdict
    ev = gate_with_reuse(gate, ws, _brief(), base_sha, cache,
                         toolchain_state=["nodejs"])
    assert "reused" not in ev
    assert executed == ["echo CHECK_OK", "echo CHECK_OK"]
    # a repeat over the new state hits
    hit = gate_with_reuse(gate, ws, _brief(), base_sha, cache,
                          toolchain_state=["nodejs"])
    assert hit["reused"] is True
    assert executed == ["echo CHECK_OK", "echo CHECK_OK"]


def test_run_command_change_invalidates(repo):
    ws, base_sha, _, _ = repo
    gate, cache = _gate(), EvidenceReuseCache()
    executed = _counting(gate)
    gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    ev = gate_with_reuse(gate, ws, _brief(run=["echo OTHER_CHECK"]),
                         base_sha, cache)
    assert "reused" not in ev
    assert executed == ["echo CHECK_OK", "echo OTHER_CHECK"]


def test_different_request_never_reuses_another_request_evidence(repo):
    """Evidence belongs to a request, not just to a tree: a second task on
    the same HEAD with the same inputs must run its own gate."""
    ws, base_sha, _, _ = repo
    gate, cache = _gate(), EvidenceReuseCache()
    executed = _counting(gate)
    gate_with_reuse(gate, ws, _brief(), base_sha, cache,
                    request_id="task-1:1")
    assert executed == ["echo CHECK_OK"]
    ev = gate_with_reuse(gate, ws, _brief(), base_sha, cache,
                         request_id="task-2:1")
    assert "reused" not in ev
    assert executed == ["echo CHECK_OK", "echo CHECK_OK"]
    # the original request redelivered still hits its own entry
    hit = gate_with_reuse(gate, ws, _brief(), base_sha, cache,
                          request_id="task-1:1")
    assert hit["reused"] is True
    assert executed == ["echo CHECK_OK", "echo CHECK_OK"]


def test_fingerprint_components_are_all_load_bearing():
    """Pure key algebra: changing exactly one component changes the key."""
    base = dict(commit_sha="a" * 40, base_ref="main",
                changed_files=["x.py"], toolchain_state=["nodejs"],
                run_commands=["pytest -q"], request_id="task-1:1")
    k = reuse_key(**base)
    assert reuse_key(**base) == k
    for field, alt in (("commit_sha", "b" * 40), ("base_ref", "dev"),
                       ("changed_files", ["x.py", "y.py"]),
                       ("toolchain_state", ["nodejs", "ripgrep"]),
                       ("run_commands", ["pytest -q", "npm test"]),
                       ("request_id", "task-2:1")):
        assert reuse_key(**{**base, field: alt}) != k


# ---------------------------------------------------------------------------
# no reuse of non-passing prior evidence
# ---------------------------------------------------------------------------

def _failing_evidence(kind: str, sha: str = "a" * 40) -> dict:
    ev = {"passed": False, "evaluated_commit": sha, "base_ref": "main",
          "changed_files_vs_base": ["x.py"], "checks": []}
    if kind == "code":
        ev.update(outcome="failed", failure_class="code",
                  checks=[{"check": "run", "cmd": "pytest", "ok": False,
                           "exit": 1}])
    elif kind == "environment":
        ev.update(outcome="failed", failure_class="environment",
                  checks=[{"check": "run", "cmd": "npm test", "ok": False,
                           "exit": 127, "env_failure": True}])
    elif kind == "inconclusive":
        ev.update(outcome="inconclusive", failure_class="inconclusive",
                  checks=[{"check": "run", "cmd": "pytest", "ok": False,
                           "incomplete": True}])
    return ev


@pytest.mark.parametrize("kind", ["code", "environment", "inconclusive"])
def test_non_passing_evidence_is_never_recorded(kind):
    ev = _failing_evidence(kind)
    assert is_reusable(ev) is False
    cache = EvidenceReuseCache()
    assert cache.record(ev) is None
    assert len(cache) == 0


@pytest.mark.parametrize("kind", ["code", "environment", "inconclusive"])
def test_non_passing_evidence_is_never_returned(kind):
    """Even if a non-passing verdict somehow entered the store, lookup refuses
    it — reuse is fail-closed."""
    ev = _failing_evidence(kind)
    cache = EvidenceReuseCache()
    key = reuse_key(commit_sha=ev["evaluated_commit"], base_ref="main",
                    changed_files=["x.py"])
    cache._entries[key] = ev  # bypass record() on purpose
    assert cache.lookup_key(key) is None
    assert cache.lookup(commit_sha=ev["evaluated_commit"], base_ref="main",
                        changed_files=["x.py"]) is None


def test_failing_gate_runs_again_on_repeat_request(repo):
    """A code-failed verdict is not cached: the repeat request re-runs the
    gate commands."""
    ws, base_sha, _, _ = repo
    gate, cache = _gate(), EvidenceReuseCache()
    executed = _counting(gate)
    brief = _brief(run=["exit 1"])

    first = gate_with_reuse(gate, ws, brief, base_sha, cache)
    assert first["passed"] is False
    assert len(cache) == 0
    second = gate_with_reuse(gate, ws, brief, base_sha, cache)
    assert "reused" not in second
    assert executed == ["exit 1", "exit 1"]


def test_pass_without_evaluated_commit_is_not_reusable():
    ev = {"passed": True, "outcome": "passed", "evaluated_commit": "",
          "base_ref": "main", "changed_files_vs_base": []}
    assert is_reusable(ev) is False
    assert key_from_evidence(ev) == ""
    cache = EvidenceReuseCache()
    assert cache.record(ev) is None


def test_toolchain_state_is_derived_from_evidence():
    ev = {"passed": True, "outcome": "passed", "evaluated_commit": "a" * 40,
          "base_ref": "main", "changed_files_vs_base": [],
          "checks": [{"check": "preflight", "ok": True,
                      "provisioned": "nodejs,npm"},
                     {"check": "run", "ok": True, "auto_installed": "ripgrep"}]}
    assert toolchain_state_from_evidence(ev) == ["nodejs", "npm", "ripgrep"]
    assert is_reusable(ev)


def test_invalidate_drops_the_entry(repo):
    ws, base_sha, _, head_sha = repo
    gate, cache = _gate(), EvidenceReuseCache()
    executed = _counting(gate)
    ev = gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    key = key_from_evidence(ev)
    assert cache.invalidate(key) is True
    assert cache.invalidate(key) is False
    gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    assert executed == ["echo CHECK_OK", "echo CHECK_OK"]
    # explicit invalidation of the inputs a request would hit
    assert cache.invalidate_inputs(commit_sha=head_sha, base_ref=base_sha,
                                   changed_files=ev["changed_files_vs_base"],
                                   run_commands=["echo CHECK_OK"])
    gate_with_reuse(gate, ws, _brief(), base_sha, cache)
    assert executed == ["echo CHECK_OK", "echo CHECK_OK", "echo CHECK_OK"]
