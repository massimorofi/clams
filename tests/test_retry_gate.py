"""Retry gate rule (#405): re-verify-then-accept replaces the new-commit mandate.

The #405 failure mode: attempt 2's branch already carried the fix commit
(``c59b5e8``) and the required commands passed, but the gate's "retry must
land a new substantive commit" mandate pushed the agent to hunt for a
fabricated "genuine residual gap". The rule now: on a retry whose branch head
equals the prior attempt's head, the gate re-runs the required commands
against the current branch state and accepts the already-committed passing
fix — no new commit required. A retry whose required commands fail still
fails the gate.

Covers :func:`clams.gate_retry.retry_reverify_decision`, its wiring into
:meth:`clams.executor.evidence.EvidenceGate.run` (``prior_attempt_head``),
and the forwarding through :func:`clams.executor.reuse.gate_with_reuse`.
"""
from __future__ import annotations

import os
import subprocess

from clams.executor.evidence import EvidenceGate
from clams.executor.reuse import EvidenceReuseCache, gate_with_reuse
from clams.executor.worktree import WorktreeManager
from clams.gate_retry import CRITERION_RETRY_REVERIFY, retry_reverify_decision

_GIT_ENV = {**os.environ, "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*"}


def _git(*args, cwd=None):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    *args], cwd=str(cwd) if cwd is not None else None,
                   check=True, capture_output=True, env=_GIT_ENV)


def _repo_with_committed_fix(tmp_path):
    """A worktree whose *prior attempt* already committed the fix.

    Returns (WorktreeManager, worktree path, prior attempt's head). The
    branch head equals the prior attempt's head: attempt 2 made no new
    commit — exactly the #405 state.
    """
    src = tmp_path / "src"
    src.mkdir()
    _git("init", "-b", "main", str(src))
    (src / "base.txt").write_text("1\n")
    _git("add", ".", cwd=src)
    _git("commit", "-m", "base", cwd=src)

    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(src))
    path, _branch = wt.add("o/r", "task1", 1, "main")
    (path / "fix.py").write_text("VALUE = 1\n")
    _git("add", ".", cwd=path)
    _git("commit", "-m", "fix: the real fix (already committed)", cwd=path)
    return wt, path, wt.head_commit(path)


def _brief(run):
    return {"run": list(run), "writable": ["**"], "forbidden": []}


def _commits_entry(evidence):
    entries = [c for c in evidence["checks"] if c.get("check") == "commits"]
    assert entries, "the gate must record a commits check"
    return entries[0]


# ------------------------------------------------- (a) accept the committed fix

def test_retry_gate_passes_when_head_equals_prior_attempt_head_and_commands_pass(
        tmp_path):
    """The acceptance criterion: branch head == prior attempt's head, required
    commands pass, NO new commit made → the gate returns pass."""
    wt, path, prior_head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)

    ev = gate.run(path, _brief(["test -f fix.py"]), base_ref=prior_head,
                  prior_attempt_head=prior_head)

    assert ev["passed"] is True, ev["reason"]
    commits = _commits_entry(ev)
    # no new commit: zero commits ahead of the baseline, yet accepted
    assert commits["count"] == 0
    assert commits["ok"] is True
    assert commits.get("retry_reverified") is True
    assert commits["prior_attempt_head"] == prior_head
    # the branch head is untouched — attempt 2 committed nothing new
    assert wt.head_commit(path) == prior_head
    assert ev["evaluated_commit"] == prior_head
    assert ev["rejections"] == []


def test_same_state_without_retry_head_still_mandates_a_commit(tmp_path):
    """Control pinning the rule change: the identical tree evaluated as a
    NON-retry (no prior_attempt_head) keeps the original mandate and fails —
    the accept path is specifically the retry re-verify rule."""
    wt, path, prior_head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)

    ev = gate.run(path, _brief(["test -f fix.py"]), base_ref=prior_head)

    assert ev["passed"] is False
    commits = _commits_entry(ev)
    assert commits["ok"] is False
    assert "retry_reverified" not in commits
    assert {r["criterion"] for r in ev["rejections"]} == {"commits"}


def test_retry_with_a_new_commit_passes_via_the_normal_commits_check(tmp_path):
    """No regression: a retry that DID land a new commit passes the ordinary
    >=1-commits check; the re-verify path is not involved."""
    wt, path, prior_head = _repo_with_committed_fix(tmp_path)
    (path / "more.py").write_text("EXTRA = 2\n")
    _git("add", ".", cwd=path)
    _git("commit", "-m", "attempt 2 adds its own commit", cwd=path)
    new_head = wt.head_commit(path)
    assert new_head != prior_head
    gate = EvidenceGate(wt)

    ev = gate.run(path, _brief(["test -f fix.py"]), base_ref=prior_head,
                  prior_attempt_head=prior_head)

    assert ev["passed"] is True, ev["reason"]
    commits = _commits_entry(ev)
    assert commits["count"] == 1
    assert "retry_reverified" not in commits


# --------------------------------------------------- (b) failing commands fail

def test_retry_gate_fails_when_required_commands_fail(tmp_path):
    """A retry whose required commands fail still fails the gate — the
    re-verify path rescues proven-good state, nothing else."""
    wt, path, prior_head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)

    ev = gate.run(path, _brief(["test -f does_not_exist.py"]),
                  base_ref=prior_head, prior_attempt_head=prior_head)

    assert ev["passed"] is False
    assert ev["outcome"] == "failed"
    commits = _commits_entry(ev)
    assert commits["ok"] is False
    assert commits.get("retry_reverified") is False
    crits = {r["criterion"] for r in ev["rejections"]}
    assert "run" in crits
    assert CRITERION_RETRY_REVERIFY in crits
    # still no new commit — the failure is the commands, not missing work
    assert wt.head_commit(path) == prior_head


def test_retry_gate_fails_when_any_of_several_commands_fails(tmp_path):
    """All required commands must pass for the accept; one failure fails."""
    wt, path, prior_head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)

    ev = gate.run(path, _brief(["test -f fix.py", "exit 3"]),
                  base_ref=prior_head, prior_attempt_head=prior_head)

    assert ev["passed"] is False
    assert _commits_entry(ev)["ok"] is False


# ------------------------------------------------------- decision-unit coverage

def test_decision_not_applied_without_a_retry_head():
    rv = retry_reverify_decision(head="abc", prior_attempt_head="",
                                 run_checks=[{"check": "run", "ok": True}])
    assert rv["applies"] is False and rv["accepted"] is False
    rv = retry_reverify_decision(head="abc", prior_attempt_head=None,
                                 run_checks=[{"check": "run", "ok": True}])
    assert rv["applies"] is False


def test_decision_not_applied_when_head_moved():
    """A retry that made a new commit is not the re-verify case; the ordinary
    commits mandate applies to it (and is satisfied by the new commit)."""
    rv = retry_reverify_decision(head="new_head", prior_attempt_head="old",
                                 run_checks=[{"check": "run", "ok": True}])
    assert rv["applies"] is False


def test_decision_accepts_unchanged_head_with_passing_commands():
    rv = retry_reverify_decision(
        head="h", prior_attempt_head="h",
        run_checks=[{"check": "run", "ok": True},
                    {"check": "run", "ok": True}])
    assert rv["applies"] is True and rv["accepted"] is True
    assert rv["commands_passed"] is True
    assert rv["rejections"] == []
    assert "no new commit required" in rv["reason"]


def test_decision_rejects_unchanged_head_with_failing_commands():
    rv = retry_reverify_decision(
        head="h", prior_attempt_head="h",
        run_checks=[{"check": "run", "ok": True},
                    {"check": "run", "ok": False, "cmd": "pytest x",
                     "exit": 1}])
    assert rv["applies"] is True and rv["accepted"] is False
    assert rv["commands_passed"] is False
    assert rv["rejections"][0]["criterion"] == CRITERION_RETRY_REVERIFY
    assert rv["rejections"][0]["evaluated_commit"] == "h"


def test_decision_fail_closed_with_no_run_commands():
    """No required commands to re-verify proves nothing — fail-closed."""
    rv = retry_reverify_decision(head="h", prior_attempt_head="h",
                                 run_checks=[])
    assert rv["applies"] is True and rv["accepted"] is False


# ------------------------------------------------------------- reuse forwarding

def test_gate_with_reuse_forwards_prior_attempt_head(tmp_path):
    wt, path, prior_head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)
    cache = EvidenceReuseCache()

    ev = gate_with_reuse(gate, path, _brief(["test -f fix.py"]), prior_head,
                         cache, prior_attempt_head=prior_head)

    assert ev["passed"] is True, ev["reason"]
    assert _commits_entry(ev).get("retry_reverified") is True
