"""Regression tests for the gate verdict parsing path (issue #414).

#414: a task was recorded as a gate failure although its verification report
passed — the captured "failure" text was the agent's own success summary
("...everything already passes — no edits to the verification scripts were
needed" followed by *passing* verify-script results), and the report was
truncated mid-sentence at ``verify_analyze…``. The verdict parser keyed on
prose/diff heuristics (no file edits, cut-off log) and flipped a passing
report into a failure.

These tests pin the fix: the verdict is derived exclusively from the report's
structured pass/fail fields (per-check ``ok`` / ``exit``), and a failure
carries the structured rejection records of the #312 taxonomy
(criterion / expected / observed / evaluated_commit) — never a reconstruction
from the report's text.
"""
from __future__ import annotations

import copy

from clams.executor.evidence import (
    FAILURE_CODE,
    FAILURE_ENVIRONMENT,
    classify_gate_failure,
)
from clams.gate_verdict import VERDICT_FAIL, VERDICT_PASS, verdict_from_report

#: the passing verification report shape from #414: the agent's success
#: summary (truncated mid-sentence at 'verify_analyze…'), no file edits, and
#: every structured check green.
PASSING_REPORT_414 = {
    "summary": (
        "All checks were run directly in this worktree and everything already "
        "passes — no edits to the verification scripts were needed. "
        "scripts/verify_clams_logo.sh: all assertions passed\n"
        "scripts/verify_analyze…"),
    "changed_files": [],
    "evaluated_commit": "3f2a1b9c8d7e6f5a4b3c2d1e0f9a8b7c6d5e4f3a",
    "checks": [
        {"check": "run", "cmd": "scripts/verify_clams_logo.sh", "exit": 0,
         "ok": True, "output_tail": "verify_clams_logo: all assertions passed\n"},
        {"check": "run", "cmd": "scripts/verify_analyze_endpoint.sh",
         "exit": 0, "ok": True, "output_tail": "verify_analyze: 200 OK\n"},
        {"check": "commits", "count": 0, "ok": True, "zero_diff": True,
         "decision": "verification-only task: checks already green on base"},
        {"check": "scope", "ok": True, "changed": []},
        {"check": "clean_tree", "ok": True},
    ],
    "rejections": [],
}

#: control: same shape, one run check failed — the verdict must be fail and
#: the cause must travel as a structured #312 rejection record.
FAILING_REPORT = {
    "summary": "Ran the verification scripts; one check did not pass.",
    "changed_files": ["src/clams/logo.py"],
    "evaluated_commit": "3f2a1b9c8d7e6f5a4b3c2d1e0f9a8b7c6d5e4f3a",
    "checks": [
        {"check": "run", "cmd": "scripts/verify_clams_logo.sh", "exit": 1,
         "ok": False, "detail": "exit 1",
         "output_tail": "logo assertion failed: expected 128px, got 64px\n"},
        {"check": "commits", "count": 1, "ok": True},
        {"check": "scope", "ok": True, "changed": ["src/clams/logo.py"]},
        {"check": "clean_tree", "ok": True},
    ],
    "rejections": [
        {"criterion": "run",
         "expected": "the run command exits 0",
         "observed": "command 'scripts/verify_clams_logo.sh'; exit 1; "
                     "output tail: logo assertion failed: expected 128px, "
                     "got 64px",
         "evaluated_commit": "3f2a1b9c8d7e6f5a4b3c2d1e0f9a8b7c6d5e4f3a"},
    ],
}


def test_passing_verification_report_yields_pass_verdict():
    """#414: the passing report — success prose, zero edits, truncated text —
    must yield a pass verdict."""
    verdict = verdict_from_report(copy.deepcopy(PASSING_REPORT_414))
    assert verdict["verdict"] == VERDICT_PASS
    assert verdict["failure_class"] == ""
    assert verdict["rejections"] == []


def test_failing_verification_report_yields_fail_verdict():
    """Control: a report with a failing check still yields a fail verdict."""
    verdict = verdict_from_report(copy.deepcopy(FAILING_REPORT))
    assert verdict["verdict"] == VERDICT_FAIL
    assert verdict["failure_class"] == FAILURE_CODE
    assert verdict["rejections"] == FAILING_REPORT["rejections"]


def test_truncated_report_text_does_not_flip_verdict():
    """The #414 report was cut off mid-sentence at 'verify_analyze…'; a
    truncated summary must not change a passing verdict."""
    report = copy.deepcopy(PASSING_REPORT_414)
    report["summary"] = report["summary"].split("verify_analyze")[0] + "…"
    assert verdict_from_report(report)["verdict"] == VERDICT_PASS


def test_zero_file_edits_does_not_flip_verdict():
    """'Gate evaluation should key on the reported check results rather than
    diff changes' (#414): an empty diff with green checks is a pass."""
    report = copy.deepcopy(PASSING_REPORT_414)
    report["changed_files"] = []
    report["checks"] = [c for c in report["checks"] if c["check"] != "commits"]
    assert verdict_from_report(report)["verdict"] == VERDICT_PASS


def test_prose_wording_does_not_flip_verdict():
    """The verdict never reads the summary: prose containing failure words
    alongside all-green structured checks is still a pass."""
    report = copy.deepcopy(PASSING_REPORT_414)
    report["summary"] = ("No failure was found; nothing failed. All checks "
                         "pass.")
    assert verdict_from_report(report)["verdict"] == VERDICT_PASS


def test_exit_code_decides_when_no_ok_flag():
    """Structured fields only: a check without an ``ok`` flag is judged by
    its exit code (the exit code is the verdict)."""
    report = {"checks": [{"check": "run", "cmd": "pytest -q", "exit": 0}]}
    assert verdict_from_report(report)["verdict"] == VERDICT_PASS
    report = {"checks": [{"check": "run", "cmd": "pytest -q", "exit": 1}]}
    assert verdict_from_report(report)["verdict"] == VERDICT_FAIL


def test_rejections_derived_from_structured_fields_when_absent():
    """A failing report without pre-baked rejections still carries #312
    records derived from the failing checks — never from prose."""
    report = copy.deepcopy(FAILING_REPORT)
    del report["rejections"]
    verdict = verdict_from_report(report)
    assert verdict["verdict"] == VERDICT_FAIL
    assert len(verdict["rejections"]) == 1
    rejection = verdict["rejections"][0]
    assert rejection["criterion"] == "run"
    assert rejection["expected"] == "the run command exits 0"
    assert "scripts/verify_clams_logo.sh" in rejection["observed"]
    assert rejection["evaluated_commit"] == FAILING_REPORT["evaluated_commit"]


def test_environment_failure_class_is_carried():
    """The failure class comes from the #312 taxonomy, not from the text: a
    missing-tool check is an environment failure."""
    report = {"checks": [{"check": "run", "cmd": "npm test", "ok": False,
                          "exit": 127, "missing_tool": "npm",
                          "env_failure": True}]}
    verdict = verdict_from_report(report)
    assert verdict["verdict"] == VERDICT_FAIL
    assert verdict["failure_class"] == FAILURE_ENVIRONMENT


def test_report_without_structured_fields_fails_closed():
    """Prose alone is not evidence: a report with no structured pass/fail
    fields fails closed with a structured rejection."""
    verdict = verdict_from_report({"summary": "everything already passes"})
    assert verdict["verdict"] == VERDICT_FAIL
    assert verdict["rejections"][0]["criterion"] == "structured_evidence"
    assert verdict_from_report(None)["verdict"] == VERDICT_FAIL


def test_top_level_passed_flag_used_when_no_checks():
    """With no per-check records the report's own structured ``passed``
    field decides — still never its prose."""
    assert verdict_from_report({"passed": True,
                                "summary": "…"})["verdict"] == VERDICT_PASS
    assert verdict_from_report({"passed": False,
                                "summary": "…"})["verdict"] == VERDICT_FAIL


def test_passing_verdict_agrees_with_gate_taxonomy():
    """The pass verdict agrees with the evidence gate's own taxonomy: a
    passing report has no failure class (:func:`classify_gate_failure`
    returns '' for a pass)."""
    verdict = verdict_from_report(copy.deepcopy(PASSING_REPORT_414))
    assert verdict["verdict"] == VERDICT_PASS
    assert classify_gate_failure({"passed": True,
                                  "checks": PASSING_REPORT_414["checks"]}) == ""
    assert verdict["failure_class"] == ""
