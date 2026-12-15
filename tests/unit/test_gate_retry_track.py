"""Gate/retry-track hardening (#499, #502, #503, #524, #525, #527).

One suite per behavior, named for the acceptance selectors:

* ``retry_summary_only`` — #499: a gate failure whose only failing check is
  the summary is classified on its own axis (summary-only, never "the code
  is wrong"), and the retry task carries an actionable reason.
* ``retry_dedupe`` — #502: a ready task whose GitHub issue is already owned
  by an earlier live or delivered sibling is dropped before dispatch.
* ``retry_passes_committed_fix`` — #503: a retry whose branch head equals
  the prior attempt's head and whose required commands pass is accepted on
  the already-committed fix — no new commit forced.
* ``postmortem_full_output`` — #524: the failing check's complete gate
  output is stored verbatim in the snapshot even under an over-budget field
  bound, with no truncation marker.
* ``prompt_render_location`` — #525: the planner spec paragraph pins the
  expected rendering location for prompt-text deliverables, in place,
  exactly once.
* ``predispatch_gate_evidence_reuse`` — #527: the pre-dispatch detector and
  the gate share one reuse-cache key derivation, so a gate-recorded PASS is
  served to the detector with zero gate commands.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from clams import prompts
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.gate_retry import (FAILURE_SUBSTANTIVE, FAILURE_SUMMARY_ONLY,
                              classify_attempt_failure,
                              retry_reverify_decision,
                              summary_only_retry_reason)
from clams.executor.evidence import EvidenceGate
from clams.executor.pre_dispatch import detect_already_done
from clams.executor.reuse import EvidenceReuseCache, gate_with_reuse
from clams.executor.worktree import WorktreeManager
from clams.planner import retry_dedupe
from clams.planner.dispatch import build_dispatch_brief, dispatch_ready
from clams.bus import InMemoryBus
from clams.postmortem import SnapshotBudget, TRUNCATION_MARKER, build_snapshot
from clams.postmortem.snapshot import ref_task

RUNNER_SRC = (Path(__file__).resolve().parents[2]
              / "src" / "clams" / "executor" / "runner.py")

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
    """base commit -> fix commit (clean tree). Returns (ws, base_sha, head)."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)
    (ws / "fix.py").write_text("FIXED = 1\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "fix: the bug", cwd=ws)
    return ws, base_sha, _git("rev-parse", "HEAD", cwd=ws)


def _summary_only_verdict() -> dict:
    return {"passed": False, "reason": "summary: incomplete report",
            "checks": [
                {"check": "run", "cmd": "pytest -q", "ok": True, "exit": 0},
                {"check": "summary", "ok": False,
                 "detail": "the summary omitted the acceptance criteria"},
            ]}


# ------------------------------------------------- #499 summary-only axis

def test_retry_summary_only_classified_separately_from_code():
    """A failure whose every failing check is the summary is summary-only —
    a distinct class from the substantive (code) failures the retry ladder
    applies to. Fail-closed: anything else is substantive."""
    assert classify_attempt_failure({"passed": True, "checks": []}) == ""
    assert classify_attempt_failure(_summary_only_verdict()) == \
        FAILURE_SUMMARY_ONLY
    assert classify_attempt_failure(
        {"passed": False,
         "checks": [{"check": "run", "ok": False, "exit": 1}]}) == \
        FAILURE_SUBSTANTIVE
    assert classify_attempt_failure(None) == FAILURE_SUBSTANTIVE
    assert classify_attempt_failure({"passed": False, "checks": []}) == \
        FAILURE_SUBSTANTIVE


def test_retry_summary_only_emits_actionable_reason_on_retry_task(db):
    """The retry brief for a summary-only failure carries the actionable
    reason (what to do instead of redoing the code); a substantive failure
    does not gain it."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    brief = {"objective": "fix the widget", "acceptance": "tests pass",
             "run": ["pytest -q"], "writable": ["src/**"], "repo": "o/r",
             "base_ref": "main"}
    tid = repo_tasks.create_task(db, wf, 1, "t1", "fix the widget",
                                 "tests pass", brief)
    s = Settings(_env_file=None)

    db.execute("UPDATE tasks SET attempt=2, status='ready', result_json=? "
               "WHERE task_id=?",
               (json.dumps({"evidence": _summary_only_verdict()}), tid))
    out = build_dispatch_brief(db, repo_tasks.get_task(db, tid), s)
    assert "summary-only gate failure" in out["prior_failure"]
    assert "restate the summary" in out["prior_failure"]

    # control: a substantive (code) failure gets no summary-only reason
    db.execute("UPDATE tasks SET result_json=? WHERE task_id=?",
               (json.dumps({"evidence": {
                   "passed": False,
                   "checks": [{"check": "run", "ok": False, "exit": 1}]}}),
                   tid))
    out2 = build_dispatch_brief(db, repo_tasks.get_task(db, tid), s)
    assert "summary-only gate failure" not in out2.get("prior_failure", "")
    assert summary_only_retry_reason(
        {"passed": False,
         "checks": [{"check": "run", "ok": False, "exit": 1}]}) == ""


# ------------------------------------------------- #502 retry dedupe

def test_retry_dedupe_drops_duplicate_retry_for_same_issue(db):
    """A ready task whose earlier sibling already owns (or delivered) the
    same GitHub issue is DROPPED; different issues and no-issue tasks stay
    VALID, and the earlier task is never dropped for its later twin."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")

    def mk(seq, title, obj, status, issue):
        brief = {"objective": obj, "acceptance": "a", "run": ["echo x"],
                 "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
        tid = repo_tasks.create_task(db, wf, seq, title, obj, "a", brief,
                                     gh_issue_number=issue)
        if status != "pending":
            db.execute("UPDATE tasks SET status=? WHERE task_id=?",
                       (status, tid))
        return tid

    t1 = mk(1, "own the issue", "repair the flaky intake sweep", "success", 42)
    t2 = mk(2, "retry the issue", "re-run intake sweep repair", "ready", 42)
    t3 = mk(3, "other work", "document the retry command", "ready", 99)
    t4 = mk(4, "no issue", "polish error messages", "ready", None)

    assert retry_dedupe.check_task(db, repo_tasks.get_task(db, t1)).status \
        == retry_dedupe.VALID
    v = retry_dedupe.check_task(db, repo_tasks.get_task(db, t2))
    assert v.status == retry_dedupe.DROPPED and v.issue_number == 42
    assert retry_dedupe.check_task(db, repo_tasks.get_task(db, t3)).status \
        == retry_dedupe.VALID
    assert retry_dedupe.check_task(db, repo_tasks.get_task(db, t4)).status \
        == retry_dedupe.VALID

    # end to end: dispatch_ready cancels the duplicate retry instead of
    # publishing it
    bus = InMemoryBus()
    dispatched = dispatch_ready(db, bus, Settings(_env_file=None))
    assert t2 not in dispatched
    assert repo_tasks.get_task(db, t2)["status"] == "cancelled"
    assert repo_tasks.get_task(db, t3)["status"] == "dispatched"


# ------------------------------------------------- #503 committed-fix pass

def test_retry_passes_committed_fix(repo):
    """A retry whose head equals the prior attempt's head and whose required
    commands pass is accepted on the already-committed fix; without the
    prior head (not a retry) or with a failing command the commits mandate
    stays in force."""
    ws, base_sha, head_sha = repo
    gate = EvidenceGate(WorktreeManager(str(ws)))
    brief = {"run": ["echo ok"], "writable": ["*.py"], "forbidden": []}

    ev = gate.run(ws, brief, base_sha, checkpoint_sha=head_sha,
                  prior_attempt_head=head_sha)
    assert ev["passed"] is True
    commits = [c for c in ev["checks"] if c["check"] == "commits"][0]
    assert commits["ok"] is True and "retry_reverify" in commits

    # not a retry (no prior head): the mandate holds and the gate fails
    ev2 = gate.run(ws, brief, base_sha, checkpoint_sha=head_sha)
    assert ev2["passed"] is False
    assert [c for c in ev2["checks"]
            if c["check"] == "commits"][0]["detail"] == "no commit on branch"

    # a retry whose required commands fail is not rescued
    ev3 = gate.run(ws, {"run": ["exit 3"], "writable": ["*.py"]}, base_sha,
                   checkpoint_sha=head_sha, prior_attempt_head=head_sha)
    assert ev3["passed"] is False

    # decision-level contract
    d = retry_reverify_decision(head="abc", prior_attempt_head=None,
                                run_checks=[{"check": "run", "ok": True}])
    assert d["applies"] is False
    d2 = retry_reverify_decision(head="abc", prior_attempt_head="abc",
                                 run_checks=[{"check": "run", "ok": False,
                                              "cmd": "pytest"}])
    assert d2["applies"] and not d2["accepted"]
    assert d2["rejections"][0]["criterion"] == "retry_reverify"


# ------------------------------------------------- #524 postmortem output

def test_postmortem_full_output_survives_over_budget(db):
    """The stored failure text equals the FULL gate output for an
    over-budget fixture, with no truncation marker — the snapshot's field
    budget may clip prose fields, never the failing check's evidence."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g",
                                        workflow_id="wf-full")
    full_output = (
        "FAILED tests/unit/test_widget.py::test_renders - AssertionError: "
        "the widget did not render on the settings page, which means the "
        "component was never mounted into the provider tree.\n"
        "FAILED tests/unit/test_widget.py::test_saves - AssertionError: the "
        "save handler dropped the payload because the form state was reset "
        "before submit completed.\n"
        "2 failed, 140 passed in 31.22s\n")
    assert len(full_output) > 80  # over the tiny field budget below
    result = {"evidence": {"passed": False, "checks": [
        {"check": "run", "cmd": "pytest -q", "ok": False, "exit": 1,
         "output_tail": full_output}]}}
    tid = repo_tasks.create_task(
        db, wf, 1, "fix widget", "make the widget render", "tests pass",
        {"objective": "make the widget render", "acceptance": "tests pass",
         "run": ["pytest -q"], "writable": ["src/**"]})
    db.execute("UPDATE tasks SET status='failed', attempt=1, result_json=? "
               "WHERE task_id=?", (json.dumps(result), tid))

    snap = build_snapshot(db, ["wf-full"],
                          budget=SnapshotBudget(max_field_chars=80,
                                                max_total_chars=200_000))
    rec = snap.evidence[ref_task(tid)]
    failing = [c for c in rec["gate_checks"] if not c["ok"]]
    assert len(failing) == 1
    assert failing[0]["failure_output"] == full_output
    assert TRUNCATION_MARKER not in failing[0]["failure_output"]


# ------------------------------------------------- #525 render location

def test_prompt_render_location_pinned_in_plan_default():
    """The planner's task-authoring paragraph pins, in place, that a
    prompt-text spec must name the expected rendering location — and the
    requirement appears exactly once (one requirement, one place)."""
    plan = prompts.PLAN_DEFAULT
    assert "rendering location" in plan
    assert plan.count("rendering location") == 1
    # inside the text-deliverable bullet of the "For each task:" paragraph
    start = plan.index("When the deliverable is text")
    end = plan.index("- When the goal names")
    assert start < plan.index("rendering location") < end
    assert plan.count("One requirement lives in exactly one place") == 1
    # the template still renders (no stray braces introduced)
    plan.format(max_tasks=5, repo="o/r", base_ref="main", goal="g")


# ------------------------------------------------- #527 shared reuse cache

def test_predispatch_gate_evidence_reuse_shared_with_gate(repo):
    """A PASS the gate records under a request identity is served to the
    pre-dispatch detector from the same cache with zero gate commands —
    pre-dispatch and gate evidence are one shared body of evidence."""
    ws, base_sha, _ = repo
    gate = EvidenceGate(WorktreeManager(str(ws)))
    cache = EvidenceReuseCache()
    brief = {"run": ["echo ok"], "writable": ["*.py"]}

    ev = gate_with_reuse(gate, ws, brief, base_sha, cache, request_id="t:1")
    assert ev["passed"] and not ev.get("reused")

    r = detect_already_done(ws, brief, base_sha, gate=gate, cache=cache,
                            request_id="t:1")
    assert r["already_done"] is True
    assert r["gate"]["source"] == "cache"
    assert r["gate"]["commands_run"] == 0

    # a different request identity is a different key: no free pass
    r2 = detect_already_done(ws, brief, base_sha, gate=gate, cache=cache,
                             request_id="other:1")
    assert r2["gate"]["source"] != "cache"

    # wiring pin: the runner derives the detector's base ref from the same
    # gate_base the gate records under (#527)
    src = RUNNER_SRC.read_text(encoding="utf-8")
    assert "msg, brief, worktree, gate_base" in src
