"""#416 — the cancellation reason is captured at the point of cancellation
and carried into the postmortem output.

The live finding this covers: a postmortem marked task ``2f2eeece``
'cancelled' while the records contained only gate output — nobody could
tell whether the cancellation was a deliberate dedupe, a timeout, or a
gate misjudgment. These tests drive the real cancel command end to end
(``drain_commands``), then run the real postmortem pipeline
(snapshot -> report -> validate) and assert the reason string survives
into the findings.
"""
from __future__ import annotations

import json

from clams.db import repo_commands, repo_projects, repo_tasks, repo_workflows
from clams.planner.commands import drain_commands
from clams.postmortem import (NO_CANCELLATION_REASON, build_report,
                              build_snapshot, validate_report)

REASON = "deliberate dedupe against task efff2858"


def _setup(db, *, status="pending"):
    """One workflow with one task parked in ``status``."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "goal")
    task = repo_tasks.create_task(db, wf, 1, "do the thing", "objective",
                                  "acceptance", {"brief": True})
    if status != "pending":
        db.execute("UPDATE tasks SET status=? WHERE task_id=?",
                   (status, task))
        db.commit()
    return wf, task


def _cancel(db, target, payload):
    repo_commands.insert_command(db, "cancel", payload, "tester",
                                 target=target)
    assert drain_commands(db) == 1


def _findings_for(db, wf):
    snap = build_snapshot(db, [wf])
    report = validate_report(build_report(snap))
    return report, {f["type"]: f for f in report["findings"]}


def test_cancelled_task_postmortem_entry_carries_the_reason(db):
    """(a) the cancelled task's postmortem entry contains the captured
    non-empty cancellation reason string."""
    wf, task = _setup(db)
    _cancel(db, task, {"reason": REASON})

    assert repo_tasks.get_task(db, task)["status"] == "cancelled"
    report, by_type = _findings_for(db, wf)

    finding = by_type["task_cancelled"]
    assert finding["cancellation_reason"] == REASON
    assert finding["cancellation_reason"].strip()  # non-empty
    assert REASON in finding["summary"]
    assert finding["workflow_id"] == wf
    # the finding cites the task and the cancellation event itself
    assert f"task:{task}" in finding["evidence_refs"]
    cited = {report["evidence"][r]["kind"] for r in finding["evidence_refs"]}
    assert "event" in cited


def test_reason_is_captured_at_the_point_of_cancellation(db):
    """The reason rides in the event payload written when the cancel command
    is applied — not reconstructed later."""
    wf, task = _setup(db)
    _cancel(db, task, {"reason": REASON})

    row = db.execute("SELECT data FROM events WHERE scope='task' "
                     "AND ref=? ORDER BY event_id DESC", (task,)).fetchone()
    data = json.loads(row["data"])
    assert data["cancellation_reason"] == REASON
    assert data["cancelled_by"] == "tester"


def test_workflow_cancellation_carries_the_reason_into_the_report(db):
    wf, task = _setup(db, status="running")
    _cancel(db, wf, {"reason": "superseded by a tighter plan"})

    assert repo_workflows.get_workflow(db, wf)["status"] == "cancelled"
    _, by_type = _findings_for(db, wf)
    assert by_type["workflow_cancelled"]["cancellation_reason"] == \
        "superseded by a tighter plan"
    assert by_type["task_cancelled"]["cancellation_reason"] == \
        "superseded by a tighter plan"


def test_missing_reason_still_produces_a_non_empty_reason(db):
    """A payload without a reason must not leave the postmortem blank: the
    captured string is non-empty and says no reason was given."""
    wf, task = _setup(db)
    _cancel(db, task, {})

    _, by_type = _findings_for(db, wf)
    reason = by_type["task_cancelled"]["cancellation_reason"]
    assert reason and reason.strip()
    assert reason.startswith(NO_CANCELLATION_REASON)
    assert "tester" in reason  # the issuer is at least recorded


def test_whitespace_only_reason_falls_back(db):
    wf, task = _setup(db)
    _cancel(db, task, {"reason": "   "})
    _, by_type = _findings_for(db, wf)
    assert by_type["task_cancelled"]["cancellation_reason"] == \
        f"{NO_CANCELLATION_REASON} (cancelled by tester)"
