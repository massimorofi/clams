"""Failure analysis of a workflow, including a workflow that *succeeded*.

The live gap this closes: a workflow that ended ``done`` after burning through
gate rejections, transport retries and unclassified crashes produced no finding
about any of it — the postmortem only spoke up when a task or workflow actually
failed. These tests drive the real pipeline (snapshot -> report -> validate) on
a migrated database and assert that:

* a failed attempt whose class is neither gate nor infra now produces an
  ``attempt_failure`` finding carrying the attempt's recorded error excerpts;
* every workflow with failure evidence gets a consolidated
  ``workflow_failure_summary`` finding plus a top-level ``failure_summaries``
  section (counts by class, retried tasks, recovered-vs-terminal failures);
* the schema bumped to 1.3.0, the new findings cite only surviving evidence,
  and the report stays deterministic and bounded.

Style mirrors tests/test_postmortem_criterion_evidence.py and
tests/test_cancellation_reason.py.
"""
from __future__ import annotations

import copy
import json

import pytest

from clams.db import repo_attempts, repo_projects, repo_tasks, repo_workflows
from clams.postmortem import (MAX_EXCERPTS_PER_FINDING, MAX_SUMMARY_REFS,
                              REPORT_SCHEMA_VERSION, ReportValidationError,
                              SnapshotBudget, build_report, build_snapshot,
                              select_terminal_workflows, validate_report)


# ------------------------------------------------------------------ builders
def _wf(conn, wf_id, status="done"):
    pid = repo_projects.upsert_project(conn, "o/r")
    repo_workflows.create_workflow(conn, pid, "adhoc", "goal",
                                   workflow_id=wf_id)
    conn.execute("UPDATE workflows SET status=? WHERE workflow_id=?",
                 (status, wf_id))
    conn.commit()
    return wf_id


def _task(conn, wf, seq, status, attempt=1, error_log=""):
    tid = repo_tasks.create_task(conn, wf, seq, f"task {seq}", "objective",
                                 "acceptance", {})
    conn.execute("UPDATE tasks SET status=?, attempt=?, error_log=? "
                 "WHERE task_id=?", (status, attempt, error_log, tid))
    conn.commit()
    return tid


def _att(conn, wf, tid, no, status="failed", cls="", excerpt=""):
    repo_attempts.record_attempt(conn, task_id=tid, workflow_id=wf,
                                 attempt_no=no, status=status,
                                 failure_class=cls, error_excerpt=excerpt)
    conn.commit()


def _report(conn, wf_ids, budget=None):
    return build_report(build_snapshot(conn, wf_ids, budget=budget))


def _seed_failure_rich(conn):
    """Two terminal workflows: a clean 'done' that burned an exec attempt, and
    a 'failed' one with a gate+exec task and a blocked task."""
    wf = _wf(conn, "wf-a", "done")
    t = _task(conn, wf, 1, "success", attempt=2)
    _att(conn, wf, t, 1, "failed", "exec", "runner crashed")
    _att(conn, wf, t, 2, "success", "", "")
    wf2 = _wf(conn, "wf-b", "failed")
    t2 = _task(conn, wf2, 1, "failed", attempt=2)
    _att(conn, wf2, t2, 1, "failed", "gate", "gate said no")
    _att(conn, wf2, t2, 2, "failed", "exec", "boom")
    _task(conn, wf2, 2, "blocked")


def _valid_finding(**extra):
    f = {"finding_id": "F001", "type": "task_failed", "severity": "error",
         "workflow_id": "w", "summary": "s", "evidence_refs": ["workflow:w"]}
    f.update(extra)
    return f


def _minimal_report(finding):
    return {"schema_version": REPORT_SCHEMA_VERSION, "report_type": "postmortem",
            "generated_at": "X", "workflow_ids": ["w"], "findings": [finding],
            "recommendations": [], "recommendations_are_proposals": True,
            "evidence": {"workflow:w": {"kind": "workflow", "workflow_id": "w",
                                        "status": "done"}}}


# ------------------------------------------------------- attempt_failure type
def test_other_class_attempt_failure_gets_a_finding(db):
    wf = _wf(db, "wf1", "done")
    t = _task(db, wf, 1, "success")
    _att(db, wf, t, 1, "failed", "exec", "runner crashed")
    report = validate_report(_report(db, [wf]))
    af = [f for f in report["findings"] if f["type"] == "attempt_failure"]
    assert len(af) == 1
    f = af[0]
    assert f["severity"] == "warn"
    assert f"task:{t}" in f["evidence_refs"]
    assert f"attempt:{t}:1" in f["evidence_refs"]
    assert "exec" in f["summary"]
    assert f["error_excerpts"] == ["runner crashed"]


def test_classified_classes_do_not_duplicate_into_attempt_failure(db):
    wf = _wf(db, "wf1", "failed")
    t = _task(db, wf, 1, "failed", attempt=3)
    _att(db, wf, t, 1, "failed", "gate", "g")
    _att(db, wf, t, 2, "failed", "infra", "i")
    _att(db, wf, t, 3, "failed", "config", "c")
    report = validate_report(_report(db, [wf]))
    types = {f["type"] for f in report["findings"]}
    assert "gate_rejected" in types
    assert "infra_failure" in types
    assert "attempt_failure" not in types


def test_blank_failure_class_is_unclassified(db):
    wf = _wf(db, "wf1", "done")
    t = _task(db, wf, 1, "success")
    _att(db, wf, t, 1, "failed", "", "lease expired mid-run")
    report = validate_report(_report(db, [wf]))
    af = [f for f in report["findings"] if f["type"] == "attempt_failure"]
    assert len(af) == 1
    assert "unclassified" in af[0]["summary"]
    assert af[0]["error_excerpts"] == ["lease expired mid-run"]


def test_success_and_cancelled_attempts_are_not_failures(db):
    wf = _wf(db, "wf1", "done")
    t = _task(db, wf, 1, "success", attempt=2)
    _att(db, wf, t, 1, "cancelled", "", "")
    _att(db, wf, t, 2, "success", "", "")
    report = validate_report(_report(db, [wf]))
    types = {f["type"] for f in report["findings"]}
    assert "attempt_failure" not in types
    assert "workflow_failure_summary" not in types


def test_error_excerpts_bounded_and_ordered(db):
    wf = _wf(db, "wf1", "done")
    t = _task(db, wf, 1, "success", attempt=6)
    for i in range(1, 7):
        _att(db, wf, t, i, "failed", "exec", f"err-{i}")
    report = validate_report(_report(db, [wf]))
    af = [f for f in report["findings"] if f["type"] == "attempt_failure"][0]
    assert len(af["error_excerpts"]) == MAX_EXCERPTS_PER_FINDING
    assert af["error_excerpts"] == ["err-1", "err-2", "err-3"]
    assert af["error_excerpts_truncated"] is True


# ------------------------------------------------ workflow_failure_summary type
def test_done_workflow_with_only_recovered_failures_summarizes(db):
    wf = _wf(db, "wf1", "done")
    t = _task(db, wf, 1, "success")
    _att(db, wf, t, 1, "failed", "transport", "net blip")
    report = validate_report(_report(db, [wf]))
    fs = [f for f in report["findings"]
          if f["type"] == "workflow_failure_summary"][0]
    assert fs["severity"] == "info"
    assert fs["failure_summary"] == {
        "workflow_id": "wf1", "workflow_status": "done", "failed_attempts": 1,
        "by_class": {"transport": 1}, "dominant_class": "transport",
        "retried_tasks": 1, "recovered_tasks": 1, "terminal_failed_tasks": 0,
        "cancelled_attempts": 0, "truncated": False}


def test_failure_summary_counts_mixed_classes_and_terminal_tasks(db):
    wf = _wf(db, "wf1", "failed")
    ta = _task(db, wf, 1, "failed", attempt=2)
    _att(db, wf, ta, 1, "failed", "gate", "g")
    _att(db, wf, ta, 2, "failed", "exec", "e")
    tb = _task(db, wf, 2, "success")
    _att(db, wf, tb, 1, "failed", "infra", "i")
    _task(db, wf, 3, "blocked")
    report = validate_report(_report(db, [wf]))
    fs = [f for f in report["findings"]
          if f["type"] == "workflow_failure_summary"][0]
    s = fs["failure_summary"]
    assert s["by_class"] == {"exec": 1, "gate": 1, "infra": 1}
    assert s["terminal_failed_tasks"] == 2
    assert s["recovered_tasks"] == 1


def test_summary_refs_capped(db):
    wf = _wf(db, "wf1", "failed")
    for seq in range(1, 4):
        t = _task(db, wf, seq, "failed", attempt=10)
        for i in range(1, 11):
            _att(db, wf, t, i, "failed", "exec", f"e{seq}-{i}")
    report = validate_report(_report(db, [wf]))
    fs = [f for f in report["findings"]
          if f["type"] == "workflow_failure_summary"][0]
    assert len(fs["evidence_refs"]) <= 1 + MAX_SUMMARY_REFS


def test_failure_summary_marks_truncated_snapshot(db):
    wf = _wf(db, "wf1", "failed")
    t = _task(db, wf, 1, "failed", attempt=3)
    for i in range(1, 4):
        _att(db, wf, t, i, "failed", "exec", f"e{i}")
    report = validate_report(
        _report(db, [wf], budget=SnapshotBudget(max_attempts_per_task=1)))
    fs = [f for f in report["findings"]
          if f["type"] == "workflow_failure_summary"][0]
    s = fs["failure_summary"]
    assert s["truncated"] is True
    assert sum(s["by_class"].values()) == 1  # only the kept attempt counted
    assert any(f["type"] == "evidence_truncated" for f in report["findings"])


def test_circuit_broken_task_failed_summary(db):
    wf = _wf(db, "wf1", "failed")
    _task(db, wf, 1, "failed", attempt=2,
          error_log="circuit break: run failed identically on 2 consecutive "
                    "attempts; retrying cannot change the outcome")
    report = validate_report(_report(db, [wf]))
    tf = [f for f in report["findings"] if f["type"] == "task_failed"][0]
    assert "circuit-broken" in tf["summary"]


# ------------------------------------------------------- determinism + bounds
def test_report_deterministic_with_new_sections(db):
    _seed_failure_rich(db)
    ids = [r["workflow_id"] for r in select_terminal_workflows(db)]
    a = build_report(build_snapshot(db, ids),
                     generated_at="2026-12-12T00:00:00Z")
    b = build_report(build_snapshot(db, ids),
                     generated_at="2026-12-12T00:00:00Z")
    # without sort_keys: pins by_class insertion order + finding order
    assert json.dumps(a) == json.dumps(b)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert [f["finding_id"] for f in a["findings"]] == \
        [f["finding_id"] for f in b["findings"]]
    assert [f["finding_id"] for f in a["findings"]] == \
        [f"F{i:03d}" for i in range(1, len(a["findings"]) + 1)]


def test_findings_cite_only_surviving_refs_under_char_budget(db):
    _seed_failure_rich(db)
    ids = [r["workflow_id"] for r in select_terminal_workflows(db)]
    snap = build_snapshot(db, ids, budget=SnapshotBudget(max_total_chars=1500))
    report = validate_report(build_report(snap))
    ev = set(report["evidence"])
    for f in report["findings"]:
        assert set(f["evidence_refs"]) <= ev


def test_empty_snapshot_has_no_failure_content(db):
    report = validate_report(build_report(build_snapshot(db, [])))
    assert report["findings"] == []
    assert report["failure_summaries"] == []


# --------------------------------------------------------------- schema + recs
def test_schema_version_is_1_3_0_and_1_2_0_rejected(db):
    assert REPORT_SCHEMA_VERSION == "1.3.0"
    _seed_failure_rich(db)
    ids = [r["workflow_id"] for r in select_terminal_workflows(db)]
    report = build_report(build_snapshot(db, ids))
    bad = copy.deepcopy(report)
    bad["schema_version"] = "1.2.0"
    with pytest.raises(ReportValidationError) as exc:
        validate_report(bad)
    assert any("schema_version" in e for e in exc.value.errors)


def test_new_finding_types_have_recommendations(db):
    _seed_failure_rich(db)
    ids = [r["workflow_id"] for r in select_terminal_workflows(db)]
    report = validate_report(build_report(build_snapshot(db, ids)))
    present = {f["type"] for f in report["findings"]}
    assert "attempt_failure" in present
    assert "workflow_failure_summary" in present
    fid_to_type = {f["finding_id"]: f["type"] for f in report["findings"]}
    for ftype in present:
        assert any(fid_to_type.get(r["finding_id"]) == ftype
                   for r in report["recommendations"]), \
            f"no recommendation for finding type {ftype}"


# ------------------------------------------------------------------ validation
def test_validation_rejects_bad_optional_fields():
    for extra, needle in (
        ({"error_excerpts": "x"}, "error_excerpts"),
        ({"failure_summary": "x"}, "failure_summary"),
        ({"error_excerpts_truncated": "yes"}, "error_excerpts_truncated"),
    ):
        report = _minimal_report(_valid_finding(**extra))
        with pytest.raises(ReportValidationError) as exc:
            validate_report(report)
        assert any(needle in e for e in exc.value.errors)


def test_minimal_1_3_0_report_without_failure_summaries_validates():
    report = _minimal_report(_valid_finding())
    assert "failure_summaries" not in report
    validate_report(report)
