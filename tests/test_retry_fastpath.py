"""Retry fast path (#607, merged proposal #215): skip full re-verification
when the branch head is unchanged and the prior failure was summary-only.

The #402/#294 pattern: attempt 3 re-ran the whole verification from scratch
against commits the prior attempt had already run every required command
against and passed — the only thing that had tripped the gate was the report/
summary. The rule now: each gate attempt records its branch head SHA
(``evaluated_commit``) and a failure classification on the summary-vs-code
axis (``summary_only`` / ``substantive``). On a retry whose head is unchanged
and whose prior failure was summary-only, the gate re-checks only the summary
requirement; the required-command runner is never invoked. A changed head or
a substantive prior failure falls back to the full re-verification path
introduced for #405 (:mod:`clams.gate_retry`).

Covers :mod:`clams.gate_retry_fastpath` (classification, per-attempt record,
decision, summary check, routing), its wiring into
:meth:`clams.executor.evidence.EvidenceGate.run`, and the forwarding through
:func:`clams.executor.reuse.gate_with_reuse`.
"""
from __future__ import annotations

import inspect
import os
import subprocess

from clams.contracts import Brief
from clams.executor.evidence import EvidenceGate
from clams.executor.reuse import EvidenceReuseCache, gate_with_reuse
from clams.executor.worktree import WorktreeManager
from clams.gate_retry import CRITERION_RETRY_REVERIFY
from clams.gate_retry_fastpath import (
    CRITERION_RETRY_FASTPATH, FAILURE_SUBSTANTIVE, FAILURE_SUMMARY_ONLY,
    PATH_FULL_REVERIFY, PATH_SUMMARY_FASTPATH, classify_attempt_failure,
    evaluate_retry_gate, gate_attempt_record, retry_fastpath_decision,
    summary_requirement_check)

_GIT_ENV = {**os.environ, "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*"}


def _git(*args, cwd=None):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    *args], cwd=str(cwd) if cwd is not None else None,
                   check=True, capture_output=True, env=_GIT_ENV)


def _repo_with_committed_fix(tmp_path):
    """A worktree whose prior attempt committed the fix on top of ``main``.

    Returns (WorktreeManager, worktree path, the prior attempt's head). The
    branch is one commit ahead of ``main``, so the commits check passes on
    its own — a summary-only failure is then the only failure left, exactly
    the state that arms the fast path.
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


def _brief(run=("test -f fix.py",), summary_required=("Verification Report",)):
    b = {"run": list(run), "writable": ["**"], "forbidden": []}
    if summary_required:
        b["summary_required"] = list(summary_required)
    return b


_GOOD_SUMMARY = "## Verification Report\nAll required commands passed."


class _ExecSpy:
    """Spy standing in for the gate's required-command runner."""

    def __init__(self, rc=0):
        self.calls = []
        self.rc = rc

    def __call__(self, cmd, worktree):
        self.calls.append(cmd)
        return self.rc, "ok\n", ""


def _summary_entries(evidence):
    return [c for c in evidence["checks"] if c.get("check") == "summary"]


# ------------------------------------------------ classification (summary-only
# vs substantive), recorded with each gate attempt

def test_classify_passing_attempt_has_no_failure():
    assert classify_attempt_failure({"passed": True, "checks": []}) == ""


def test_classify_summary_only_when_only_the_summary_tripped():
    verdict = {"passed": False, "checks": [
        {"check": "run", "ok": True}, {"check": "commits", "ok": True},
        {"check": "summary", "ok": False}]}
    assert classify_attempt_failure(verdict) == FAILURE_SUMMARY_ONLY


def test_classify_substantive_when_a_required_command_failed():
    verdict = {"passed": False, "checks": [
        {"check": "run", "ok": False}, {"check": "summary", "ok": True}]}
    assert classify_attempt_failure(verdict) == FAILURE_SUBSTANTIVE


def test_classify_substantive_when_summary_and_code_both_failed():
    verdict = {"passed": False, "checks": [
        {"check": "run", "ok": False}, {"check": "summary", "ok": False}]}
    assert classify_attempt_failure(verdict) == FAILURE_SUBSTANTIVE


def test_classify_fail_closed_on_missing_or_unparseable_verdict():
    assert classify_attempt_failure(None) == FAILURE_SUBSTANTIVE
    assert classify_attempt_failure({}) == FAILURE_SUBSTANTIVE
    # a failed verdict with no identifiable failing check proves nothing
    assert classify_attempt_failure({"passed": False, "checks": []}) == \
        FAILURE_SUBSTANTIVE


def test_gate_attempt_record_carries_head_sha_and_classification():
    verdict = {"passed": False, "evaluated_commit": "abc123",
               "checks": [{"check": "run", "ok": True},
                          {"check": "summary", "ok": False}]}
    rec = gate_attempt_record(verdict)
    assert rec == {"head": "abc123",
                   "failure_classification": FAILURE_SUMMARY_ONLY,
                   "passed": False}


# ------------------------------------------------------- the fast-path decision

def test_fastpath_applies_only_when_all_conditions_hold():
    d = retry_fastpath_decision(head="h", prior_attempt_head="h",
                                prior_failure_classification=(
                                    FAILURE_SUMMARY_ONLY),
                                has_summary_requirement=True)
    assert d["applies"] is True
    assert d["path"] == PATH_SUMMARY_FASTPATH


def test_fastpath_not_applied_when_head_moved():
    d = retry_fastpath_decision(head="new", prior_attempt_head="old",
                                prior_failure_classification=(
                                    FAILURE_SUMMARY_ONLY),
                                has_summary_requirement=True)
    assert d["applies"] is False and d["path"] == PATH_FULL_REVERIFY


def test_fastpath_not_applied_when_prior_failure_substantive():
    d = retry_fastpath_decision(head="h", prior_attempt_head="h",
                                prior_failure_classification=(
                                    FAILURE_SUBSTANTIVE),
                                has_summary_requirement=True)
    assert d["applies"] is False and d["path"] == PATH_FULL_REVERIFY


def test_fastpath_not_applied_without_prior_head_or_classification():
    for kwargs in ({"prior_attempt_head": "",
                    "prior_failure_classification": FAILURE_SUMMARY_ONLY},
                   {"prior_attempt_head": "h", "prior_failure_classification": ""},
                   {"prior_attempt_head": "h",
                    "prior_failure_classification": "bogus"}):
        d = retry_fastpath_decision(head="h",
                                    has_summary_requirement=True, **kwargs)
        assert d["applies"] is False, kwargs


def test_fastpath_not_applied_without_a_summary_requirement():
    """Nothing to re-check => no fast path; fail closed to full re-verify."""
    d = retry_fastpath_decision(head="h", prior_attempt_head="h",
                                prior_failure_classification=(
                                    FAILURE_SUMMARY_ONLY),
                                has_summary_requirement=False)
    assert d["applies"] is False and d["path"] == PATH_FULL_REVERIFY


# ------------------------------------------------------- the summary check

def test_summary_requirement_check_names_missing_elements():
    entry = summary_requirement_check("all done", ["Verification Report"])
    assert entry["ok"] is False
    assert entry["missing"] == ["Verification Report"]
    assert "Verification Report" in entry["detail"]
    ok = summary_requirement_check(_GOOD_SUMMARY, ["Verification Report"])
    assert ok["ok"] is True and "missing" not in ok


# --------------------------------- routing with a fake required-command runner

class _FakeRunner:
    def __init__(self, checks):
        self.checks = checks
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.checks


def test_evaluate_retry_gate_fastpath_never_invokes_the_runner():
    runner = _FakeRunner([{"check": "run", "ok": True}])
    out = evaluate_retry_gate(
        head="h", prior_attempt_head="h",
        prior_failure_classification=FAILURE_SUMMARY_ONLY,
        run_required_commands=runner,
        check_summary=lambda: summary_requirement_check(
            _GOOD_SUMMARY, ["Verification Report"]),
        has_summary_requirement=True)
    assert out["path"] == PATH_SUMMARY_FASTPATH
    assert out["accepted"] is True
    assert runner.calls == 0, "the fast path must not run required commands"
    assert out["checks"][0]["check"] == "summary"


def test_evaluate_retry_gate_fastpath_rejects_deficient_summary_without_runner():
    runner = _FakeRunner([{"check": "run", "ok": True}])
    out = evaluate_retry_gate(
        head="h", prior_attempt_head="h",
        prior_failure_classification=FAILURE_SUMMARY_ONLY,
        run_required_commands=runner,
        check_summary=lambda: summary_requirement_check(
            "all done", ["Verification Report"]),
        has_summary_requirement=True)
    assert out["path"] == PATH_SUMMARY_FASTPATH
    assert out["accepted"] is False
    assert runner.calls == 0
    assert out["rejections"][0]["criterion"] == CRITERION_RETRY_FASTPATH
    assert out["rejections"][0]["evaluated_commit"] == "h"


def test_evaluate_retry_gate_changed_head_invokes_full_reverify():
    runner = _FakeRunner([{"check": "run", "ok": True}])
    out = evaluate_retry_gate(
        head="new", prior_attempt_head="old",
        prior_failure_classification=FAILURE_SUMMARY_ONLY,
        run_required_commands=runner,
        check_summary=lambda: {"check": "summary", "ok": True},
        has_summary_requirement=True)
    assert out["path"] == PATH_FULL_REVERIFY
    assert runner.calls == 1, "changed head must trigger the full path"
    assert out["reverify"]["applies"] is False  # head moved: #405 not in play


def test_evaluate_retry_gate_substantive_prior_invokes_full_reverify():
    runner = _FakeRunner([{"check": "run", "ok": True}])
    out = evaluate_retry_gate(
        head="h", prior_attempt_head="h",
        prior_failure_classification=FAILURE_SUBSTANTIVE,
        run_required_commands=runner,
        check_summary=lambda: {"check": "summary", "ok": True},
        has_summary_requirement=True)
    assert out["path"] == PATH_FULL_REVERIFY
    assert runner.calls == 1


def test_evaluate_retry_gate_full_path_falls_back_to_405_reverify():
    """Unchanged head + substantive prior failure: the #405 path re-runs the
    commands and accepts the already-committed fix when they pass."""
    runner = _FakeRunner([{"check": "run", "ok": True}])
    out = evaluate_retry_gate(
        head="h", prior_attempt_head="h",
        prior_failure_classification=FAILURE_SUBSTANTIVE,
        run_required_commands=runner,
        check_summary=lambda: {"check": "summary", "ok": True},
        has_summary_requirement=True)
    assert out["reverify"]["applies"] is True
    assert out["reverify"]["accepted"] is True


# ------------------------------------------- EvidenceGate.run integration

def test_prior_attempt_records_head_and_summary_only_classification(tmp_path):
    """The recording half of the rule: a run whose required commands all
    passed but whose summary tripped records the head SHA and summary_only."""
    wt, path, head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)
    spy = _ExecSpy()
    gate._exec = spy

    ev = gate.run(path, _brief(), base_ref="main",
                  agent_summary="all done")  # missing the required element

    assert ev["passed"] is False
    assert spy.calls == ["test -f fix.py"]
    assert ev["evaluated_commit"] == head
    assert ev["failure_classification"] == FAILURE_SUMMARY_ONLY
    assert _summary_entries(ev)[0]["ok"] is False


def test_retry_fastpath_runs_summary_check_without_the_command_runner(
        tmp_path):
    """The acceptance criterion: unchanged head + summary-only prior failure
    => the summary check runs and the required-command runner is never
    invoked; the gate passes on a now-adequate summary."""
    wt, path, head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)
    spy = _ExecSpy()
    gate._exec = spy

    ev = gate.run(path, _brief(), base_ref="main",
                  prior_attempt_head=head,
                  prior_failure_classification=FAILURE_SUMMARY_ONLY,
                  agent_summary=_GOOD_SUMMARY)

    assert ev["passed"] is True, ev["reason"]
    assert spy.calls == [], "fast path must not invoke the required commands"
    summary = _summary_entries(ev)
    assert summary and summary[0]["ok"] is True
    assert summary[0].get("fastpath") is True
    assert summary[0]["prior_attempt_head"] == head
    assert ev["failure_classification"] == ""


def test_retry_fastpath_still_fails_when_summary_still_deficient(tmp_path):
    wt, path, head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)
    spy = _ExecSpy()
    gate._exec = spy

    ev = gate.run(path, _brief(), base_ref="main",
                  prior_attempt_head=head,
                  prior_failure_classification=FAILURE_SUMMARY_ONLY,
                  agent_summary="still no report here")

    assert ev["passed"] is False
    assert spy.calls == []
    assert _summary_entries(ev)[0]["ok"] is False
    assert {r["criterion"] for r in ev["rejections"]} == {"summary"}
    # still summary-only: the next retry may take the fast path again
    assert ev["failure_classification"] == FAILURE_SUMMARY_ONLY


def test_retry_full_reverify_when_head_changed(tmp_path):
    """Head moved => the fast path is void; the required commands run again."""
    wt, path, prior_head = _repo_with_committed_fix(tmp_path)
    (path / "more.py").write_text("EXTRA = 2\n")
    _git("add", ".", cwd=path)
    _git("commit", "-m", "attempt 2 commits", cwd=path)
    assert wt.head_commit(path) != prior_head

    gate = EvidenceGate(wt)
    spy = _ExecSpy()
    gate._exec = spy

    ev = gate.run(path, _brief(), base_ref="main",
                  prior_attempt_head=prior_head,
                  prior_failure_classification=FAILURE_SUMMARY_ONLY,
                  agent_summary=_GOOD_SUMMARY)

    assert spy.calls == ["test -f fix.py"]
    assert ev["passed"] is True, ev["reason"]
    assert not any(c.get("fastpath") for c in ev["checks"])


def test_retry_full_reverify_when_prior_failure_substantive(tmp_path):
    """Substantive prior failure + unchanged head => the #405 full
    re-verification path runs the commands and accepts the committed fix."""
    wt, path, head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)
    spy = _ExecSpy()
    gate._exec = spy

    # baseline == head: zero commits ahead, so acceptance rides on the #405
    # re-verify path — proving the fallback is the previous task's rule
    ev = gate.run(path, _brief(), base_ref=head,
                  prior_attempt_head=head,
                  prior_failure_classification=FAILURE_SUBSTANTIVE,
                  agent_summary=_GOOD_SUMMARY)

    assert spy.calls == ["test -f fix.py"]
    assert ev["passed"] is True, ev["reason"]
    commits = [c for c in ev["checks"] if c.get("check") == "commits"][0]
    assert commits.get("retry_reverified") is True
    crits = {r["criterion"] for r in ev["rejections"]}
    assert CRITERION_RETRY_REVERIFY not in crits  # accepted, not rejected


def test_retry_full_reverify_when_no_summary_requirement_declared(tmp_path):
    """No summary requirement to re-check => fail closed to the full path."""
    wt, path, head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)
    spy = _ExecSpy()
    gate._exec = spy

    ev = gate.run(path, _brief(summary_required=None), base_ref="main",
                  prior_attempt_head=head,
                  prior_failure_classification=FAILURE_SUMMARY_ONLY,
                  agent_summary=_GOOD_SUMMARY)

    assert spy.calls == ["test -f fix.py"]
    assert ev["passed"] is True


def test_gate_records_classification_on_a_substantive_failure(tmp_path):
    """A failing required command is substantive, recorded with the head."""
    wt, path, head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)
    spy = _ExecSpy(rc=1)
    gate._exec = spy

    ev = gate.run(path, _brief(), base_ref="main", agent_summary=_GOOD_SUMMARY)

    assert ev["passed"] is False
    assert ev["failure_classification"] == FAILURE_SUBSTANTIVE
    assert ev["evaluated_commit"] == head


def test_gate_with_reuse_forwards_fastpath_params(tmp_path):
    wt, path, head = _repo_with_committed_fix(tmp_path)
    gate = EvidenceGate(wt)
    spy = _ExecSpy()
    gate._exec = spy
    cache = EvidenceReuseCache()

    ev = gate_with_reuse(gate, path, _brief(), "main", cache,
                         prior_attempt_head=head,
                         prior_failure_classification=FAILURE_SUMMARY_ONLY,
                         agent_summary=_GOOD_SUMMARY)

    assert ev["passed"] is True, ev["reason"]
    assert spy.calls == []
    assert _summary_entries(ev) and _summary_entries(ev)[0]["fastpath"]


# ------------------------------------------------------- static wiring pins
# (a gate rule with no production caller is the tested-island gap: pin the
# call sites so the fast path cannot silently detach from the gate)

def test_evidence_gate_run_wires_the_fastpath():
    src = inspect.getsource(EvidenceGate.run)
    assert "retry_fastpath_decision(" in src
    assert "summary_requirement_check(" in src
    assert "classify_attempt_failure(" in src


def test_brief_model_carries_the_fastpath_fields():
    assert "summary_required" in Brief.model_fields
    assert "prior_failure_classification" in Brief.model_fields
