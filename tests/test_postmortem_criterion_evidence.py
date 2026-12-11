"""#426 — the postmortem reports one evidence entry per acceptance criterion.

The live finding: a 'done' workflow's postmortem listed task outcomes and
touched files, so verifying that each acceptance criterion was met meant
manually mapping test files to criteria after the fact. The report now
renders, per task section, one evidence entry per declared acceptance
criterion — the criterion text, its pass/fail outcome, and the gate/command
evidence backing it — so a 'done' status is self-verifying and an unmet
criterion is visible without reading the code.

Drives the real pipeline (snapshot -> report -> validate) on a migrated
database, the way tests/test_cancellation_reason.py does for #416.
"""
from __future__ import annotations

import json

from clams.db import repo_attempts, repo_projects, repo_tasks, repo_workflows
from clams.postmortem import (CRITERION_FAIL, CRITERION_NO_EVIDENCE,
                              CRITERION_PASS, REPORT_SCHEMA_VERSION,
                              build_report, build_snapshot, validate_report)

CRITERIA = [
    "tests/test_blocked_tasks.py covers blocked tasks",
    "tests/test_cancelled_required.py covers cancelled required tasks",
    "tests/test_all_required_success.py proves all-required-success completion",
]

CHECKS = [
    {"check": "run", "cmd": "python -m pytest tests/test_blocked_tasks.py -q",
     "ok": True, "detail": "3 passed"},
    {"check": "run",
     "cmd": "python -m pytest tests/test_cancelled_required.py -q",
     "ok": True, "detail": "2 passed"},
    {"check": "run",
     "cmd": "python -m pytest tests/test_all_required_success.py -q",
     "ok": False, "detail": "1 failed"},
]


def _setup(db, *, criteria=CRITERIA, acceptance="", checks=CHECKS):
    """One workflow with one task declaring ``criteria`` and carrying ``checks``."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "goal")
    brief = {"language": "python"}
    if criteria is not None:
        brief["acceptance_criteria"] = criteria
    task = repo_tasks.create_task(db, wf, 1, "cover the cancellation matrix",
                                  "objective", acceptance, brief)
    result = {"outcome": "success", "evidence": {"checks": checks}}
    db.execute("UPDATE tasks SET status='success', result_json=? "
               "WHERE task_id=?", (json.dumps(result), task))
    db.commit()
    return wf, task


def _task_section(db, wf, task):
    """The task's postmortem section, from the real validated pipeline."""
    report = validate_report(build_report(build_snapshot(db, [wf])))
    return {s["task_id"]: s for s in report["tasks"]}[task], report


def test_each_criterion_gets_its_own_evidence_entry(db):
    """(a) a task with multiple acceptance criteria renders one evidence
    entry per criterion, each with its own outcome and backing command."""
    wf, task = _setup(db)
    section, report = _task_section(db, wf, task)

    assert report["schema_version"] == REPORT_SCHEMA_VERSION
    entries = section["acceptance_evidence"]
    # one entry per criterion, in declared order, each carrying its text
    assert [e["criterion"] for e in entries] == CRITERIA
    # each has its own outcome: the two passing checks pass, the failing one fails
    assert [e["outcome"] for e in entries] == [CRITERION_PASS, CRITERION_PASS,
                                               CRITERION_FAIL]
    # each entry cites the gate command that demonstrates it
    assert entries[0]["evidence"][0]["cmd"] == CHECKS[0]["cmd"]
    assert entries[1]["evidence"][0]["cmd"] == CHECKS[1]["cmd"]
    assert entries[2]["evidence"][0]["cmd"] == CHECKS[2]["cmd"]
    # and the evidence is resolvable to the task record it came from
    for e in entries:
        assert f"task:{task}" in e["evidence_refs"]


def test_criterion_without_backing_check_is_reported_as_no_evidence(db):
    """A criterion no recorded check demonstrates is an honest gap, never a
    pass inferred from the task's aggregate 'success' status."""
    wf, task = _setup(db, criteria=CRITERIA + [
        "tests/test_unmet.py proves the unmet thing"])
    section, _ = _task_section(db, wf, task)
    entry = section["acceptance_evidence"][-1]

    assert entry["criterion"] == "tests/test_unmet.py proves the unmet thing"
    assert entry["outcome"] == CRITERION_NO_EVIDENCE
    assert entry["evidence"] == []
    assert entry["evidence_refs"] == [f"task:{task}"]


def test_criteria_fall_back_to_the_acceptance_text(db):
    """A task predating the #313 brief contract still gets per-criterion
    entries: the free-text acceptance column is split into criteria."""
    wf, task = _setup(db, criteria=None, acceptance=(
        "tests/test_blocked_tasks.py covers blocked tasks;\n"
        "tests/test_cancelled_required.py covers cancelled required tasks"))
    section, _ = _task_section(db, wf, task)
    entries = section["acceptance_evidence"]

    assert [e["criterion"] for e in entries] == [
        "tests/test_blocked_tasks.py covers blocked tasks",
        "tests/test_cancelled_required.py covers cancelled required tasks"]
    assert [e["outcome"] for e in entries] == [CRITERION_PASS, CRITERION_PASS]


def test_attempt_checks_back_a_criterion(db):
    """Evidence recorded on a task_attempt (exit-code verdicts) backs the
    criterion it demonstrates, cited by attempt ref."""
    wf, task = _setup(db, checks=[])
    repo_attempts.record_attempt(db, task_id=task, workflow_id=wf,
                                 attempt_no=1, status="success",
                                 checks=[{"cmd": "python -m pytest "
                                                 "tests/test_blocked_tasks.py -q",
                                          "exit": 0, "tail": "3 passed"}])
    db.commit()
    section, _ = _task_section(db, wf, task)
    entries = section["acceptance_evidence"]

    assert entries[0]["outcome"] == CRITERION_PASS
    assert entries[0]["evidence_refs"] == [f"attempt:{task}:1"]
    assert entries[0]["evidence"][0]["detail"] == "3 passed"
    # the other two criteria have no attempt evidence and stay honest gaps
    assert entries[1]["outcome"] == CRITERION_NO_EVIDENCE
    assert entries[2]["outcome"] == CRITERION_NO_EVIDENCE


def test_task_without_declared_criteria_invents_nothing(db):
    """A task that declared no acceptance criteria yields an empty evidence
    list — the report does not fabricate criteria to fill the section."""
    wf, task = _setup(db, criteria=[], acceptance="")
    section, _ = _task_section(db, wf, task)

    assert section["status"] == "success"
    assert section["acceptance_evidence"] == []
