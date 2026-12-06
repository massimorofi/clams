"""Fix-verification gate (clams.fixgate) — the #201/#290 completion check.

Test vectors ported from the Go reference package's workflow_test.go /
evidence semantics (the package was removed; the gate now lives in the
running Python system). A workflow may reach 'done' only with at least one
accepted piece of concrete fix evidence tied to its issue; otherwise the
gate produces a structured, non-empty FailureReason.
"""
from __future__ import annotations

import json

import pytest

from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.fixgate import (
    CODE_FIX_VERIFICATION_MISSING,
    CODE_FIX_VERIFICATION_REJECTED,
    CODE_UNSPECIFIED_FAILURE,
    KIND_REGRESSION_TEST,
    KIND_VERIFICATION,
    REQUIRED_KINDS,
    FailureReason,
    FixEvidence,
    RejectedEvidence,
    apply_gate,
    collect_fix_evidence,
    missing_kinds,
    normalize_issue_ref,
    validate_evidence,
)

ISSUE = "#201"


def ev(**kw) -> FixEvidence:
    base = dict(kind=KIND_REGRESSION_TEST, issue_ref=ISSUE,
                reference="TestIssue201BugIsFixed", ran=True, passed=True,
                detail="--- PASS: TestIssue201BugIsFixed (0.04s)")
    base.update(kw)
    return FixEvidence(**base)


# ------------------------------------------------------------- issue refs
@pytest.mark.parametrize("raw, want", [
    ("#201", "201"),
    ("201", "201"),
    ("issue 201", "201"),
    ("ISSUE #201", "201"),
    ("  #42  ", "42"),
    ("issue #7", "7"),
    ("", ""),
    ("   ", ""),
])
def test_normalize_issue_ref(raw, want):
    assert normalize_issue_ref(raw) == want


# ------------------------------------------------------------- validation
def test_passing_regression_test_is_accepted():
    assert validate_evidence(ev(), ISSUE) == ""


def test_passing_verification_command_is_accepted():
    assert validate_evidence(
        ev(kind=KIND_VERIFICATION, reference="pytest tests/test_issue_201.py",
           detail="1 passed in 0.42s"), ISSUE) == ""


@pytest.mark.parametrize("field, value, reason_part", [
    ("ran", False, "was not run"),
    ("passed", False, "did not pass"),
    ("detail", "   ", "no observed result"),
    ("reference", "", "no reference"),
    ("issue_ref", "#999", "not the workflow's issue"),
    ("issue_ref", "", "does not reference the workflow's issue"),
    ("kind", "vibes", "unknown evidence kind"),
])
def test_rejection_table(field, value, reason_part):
    reason = validate_evidence(ev(**{field: value}), ISSUE)
    assert reason and reason_part in reason


#: Commands that can exit zero with the bug still present (is_vacuous_check).
VACUOUS_COMMANDS = [
    "grep -rq foo src/",
    "command -v go",
    "if command -v go; then go build ./...; fi",
    "true; grep something",
]

#: Real verification commands: the grep is negated or chained, not a guard.
REAL_COMMANDS = [
    "go test ./... -count=1",
    "pytest tests/test_issue_201.py",
    "! grep -rq TODO src/",
    "go build ./... && go test ./...",
]


@pytest.mark.parametrize("cmd", VACUOUS_COMMANDS)
def test_vacuous_verification_is_rejected(cmd):
    reason = validate_evidence(
        ev(kind=KIND_VERIFICATION, reference=cmd, detail="exit 0"), ISSUE)
    assert "exit zero" in reason


@pytest.mark.parametrize("cmd", REAL_COMMANDS)
def test_real_verification_command_is_accepted(cmd):
    assert validate_evidence(
        ev(kind=KIND_VERIFICATION, reference=cmd, detail="ok"), ISSUE) == ""


def test_vacuous_rule_only_applies_to_verification_kind():
    # A regression test is validated by its name and verdict, not its text:
    # the vacuous-command rule is the verification kind's guard.
    assert validate_evidence(
        ev(kind=KIND_REGRESSION_TEST, reference="grep -rq foo src/",
           detail="ok"), ISSUE) == ""


def test_issue_tie_is_skipped_when_workflow_has_no_issue():
    assert validate_evidence(ev(issue_ref=""), "") == ""


# ------------------------------------------------------------ missing kinds
def test_missing_kinds_falls_back_to_all_required():
    rejected = [RejectedEvidence(kind=k, reference="r", reason="x")
                for k in REQUIRED_KINDS]
    assert missing_kinds(rejected) == list(REQUIRED_KINDS)
    assert missing_kinds([]) == list(REQUIRED_KINDS)


def test_missing_kinds_reports_only_unattempted():
    rejected = [RejectedEvidence(kind=KIND_REGRESSION_TEST, reference="r",
                                 reason="x")]
    assert missing_kinds(rejected) == [KIND_VERIFICATION]


# ----------------------------------------------------------- failure reason
def test_failure_reason_render_is_never_empty():
    reason = FailureReason(
        code=CODE_FIX_VERIFICATION_REJECTED, issue_ref=ISSUE,
        missing=[KIND_REGRESSION_TEST],
        rejected=[RejectedEvidence(kind=KIND_VERIFICATION,
                                   reference="grep -rq x", reason="vacuous")])
    text = reason.render()
    assert CODE_FIX_VERIFICATION_REJECTED in text
    assert "workflow could not be verified as fixed" in text
    assert ISSUE in text
    assert KIND_REGRESSION_TEST in text
    assert "grep -rq x" in text and "vacuous" in text


def test_failure_reason_dict_omitempty_and_roundtrip():
    bare = FailureReason(code=CODE_UNSPECIFIED_FAILURE)
    assert bare.to_dict() == {"code": CODE_UNSPECIFIED_FAILURE}
    assert bare.render().startswith(CODE_UNSPECIFIED_FAILURE)
    full = FailureReason(
        code=CODE_FIX_VERIFICATION_MISSING, issue_ref=ISSUE,
        missing=list(REQUIRED_KINDS),
        rejected=[RejectedEvidence(kind=KIND_VERIFICATION, reference="c",
                                   reason="r")])
    assert FailureReason.from_dict(full.to_dict()).render() == full.render()


def test_failure_reason_from_dict_tolerates_garbage():
    reason = FailureReason.from_dict(
        {"code": "x", "rejected": ["not-a-dict", {"kind": "k"}]})
    assert [r.kind for r in reason.rejected] == ["k"]


def test_failure_reason_detail_roundtrip():
    """Non-gate codes carry a free-text detail that replaces the gate's
    fixed sentence in the rendering (plan_validation_failed shape)."""
    r = FailureReason(code="plan_validation_failed", issue_ref="#278",
                      detail="task 1 has a verification command: grep -rq x .")
    d = r.to_dict()
    assert d["detail"] == r.detail
    back = FailureReason.from_dict(d)
    assert back.detail == r.detail
    msg = back.render()
    assert msg.startswith("plan_validation_failed: task 1")
    assert "(issue #278)" in msg
    # gate codes without detail keep the original rendering and wire shape
    g = FailureReason(code=CODE_FIX_VERIFICATION_MISSING, issue_ref=ISSUE)
    assert "detail" not in g.to_dict()
    assert g.render().startswith(
        f"{CODE_FIX_VERIFICATION_MISSING}: workflow could not be verified")


# ------------------------------------------------------------- db-backed
def _seed_workflow(db, issue=201, checks=None):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "fix the bug",
                                        gh_issue_number=issue)
    if checks is not None:
        brief = {"objective": "o", "acceptance": "a", "run": ["pytest"],
                 "writable": ["*.py"], "repo": "o/r"}
        t = repo_tasks.create_task(db, wf, 1, "verify", "o", "a", brief)
        db.execute(
            "UPDATE tasks SET status='success', result_json=? WHERE task_id=?",
            (json.dumps({"outcome": "success",
                         "evidence": {"passed": True, "checks": checks}}), t))
    return wf


def test_collect_fix_evidence_derives_from_run_checks(db):
    wf = _seed_workflow(db, checks=[
        {"check": "run", "cmd": "pytest tests/test_issue_201.py", "exit": 0,
         "output_tail": "1 passed in 0.4s"},
        {"check": "run", "cmd": "pytest tests/test_other.py", "exit": 1,
         "output_tail": "FAILED"},
        {"check": "commit", "sha": "abc"},
        {"check": "run", "cmd": "test -s out.txt", "exit": 0},
    ])
    evidence = collect_fix_evidence(db, wf)
    cmds = [e.reference for e in evidence]
    assert cmds == ["pytest tests/test_issue_201.py", "test -s out.txt"]
    assert all(e.kind == KIND_VERIFICATION and e.issue_ref == "#201"
               for e in evidence)
    # a silent harness-run check still carries the recorded verdict
    assert evidence[1].detail == "exit 0 (no output recorded)"


def test_collect_fix_evidence_survives_garbage_result_json(db):
    wf = _seed_workflow(db, checks=None)
    brief = {"objective": "o", "acceptance": "a", "run": [], "writable": [],
             "repo": "o/r"}
    t = repo_tasks.create_task(db, wf, 1, "broken", "o", "a", brief)
    db.execute("UPDATE tasks SET result_json='not json' WHERE task_id=?",
               (t,))
    assert collect_fix_evidence(db, wf) == []


def test_apply_gate_no_evidence_is_missing(db):
    wf = _seed_workflow(db, checks=None)
    failure = apply_gate(db, wf)
    assert failure["code"] == CODE_FIX_VERIFICATION_MISSING
    assert failure["issue_ref"] == "#201"
    assert set(failure["missing"]) == set(REQUIRED_KINDS)
    text = FailureReason.from_dict(failure).render()
    assert "regression_test" in text


def test_apply_gate_only_vacuous_evidence_is_rejected(db):
    wf = _seed_workflow(db, checks=[
        {"check": "run", "cmd": "grep -rq foo src/", "exit": 0,
         "output_tail": "src/a.py: foo"}])
    failure = apply_gate(db, wf)
    assert failure["code"] == CODE_FIX_VERIFICATION_REJECTED
    assert len(failure["rejected"]) == 1
    assert "exit zero" in failure["rejected"][0]["reason"]


def test_apply_gate_accepts_real_verification(db):
    wf = _seed_workflow(db, checks=[
        {"check": "run", "cmd": "grep -rq foo src/", "exit": 0,
         "output_tail": "found"},
        {"check": "run", "cmd": "pytest tests/test_issue_201.py", "exit": 0,
         "output_tail": "1 passed"}])
    assert apply_gate(db, wf) is None


def test_apply_gate_workflow_without_issue_still_needs_evidence(db):
    wf = _seed_workflow(db, issue=None, checks=None)
    failure = apply_gate(db, wf)
    assert failure["code"] == CODE_FIX_VERIFICATION_MISSING
    assert "issue_ref" not in failure


def test_block_reason_codes_roundtrip():
    """The two review.py block paths (stranded tasks, replans exhausted)
    record these codes; the UI renders whatever round-trips."""
    from clams.fixgate import CODE_REPLANS_EXHAUSTED, CODE_TASKS_STRANDED
    for code in (CODE_REPLANS_EXHAUSTED, CODE_TASKS_STRANDED):
        r = FailureReason(code=code, issue_ref="#1",
                          detail="[failed] t1 (exit 127)")
        back = FailureReason.from_dict(json.loads(json.dumps(r.to_dict())))
        assert back.code == code
        assert "exit 127" in back.render()
