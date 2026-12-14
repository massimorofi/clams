"""needs_landing is actionable without a manually raised bespoke workflow.

Two halves:

* the serialized status payload distinguishes the three green outcomes —
  plain ``done`` (nothing to land), ``landed`` (work proven on main) and
  ``needs_landing`` (green but unmerged) — so a consumer never re-derives
  "is this actually on main?" from a bare status string
  (:func:`clams.contracts.workflow_status_payload`);
* dispatching from a needs_landing workflow immediately yields a landing
  follow-up task (:mod:`clams.planner.dispatch`): a merge-and-resolve task
  whose objective references the recorded conflicting paths and whose
  writable scope is exactly those paths plus the workflow's declared
  deliverable files (:func:`clams.planner.deliverable_scope.landing_scope`).
"""
from __future__ import annotations

import json

from clams import contracts
from clams.config import Settings
from clams.db import repo_events, repo_projects, repo_tasks, repo_workflows
from clams.planner import deliverable_scope, dispatch
from clams.planner.review import apply_event


def _green_unmerged_workflow(db, *, deliverables=None, test_file=None):
    """Drive the completion path to a green-but-unmerged workflow.

    One task succeeds with changes produced and the planner has no git
    access to prove the merge, so the workflow is persisted as
    ``needs_landing`` (never the unqualified ``done``). Returns the
    workflow id.
    """
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["src/**"], "repo": "o/r"}
    if deliverables:
        brief["deliverables"] = list(deliverables)
    if test_file:
        brief["test_file"] = test_file
    t = repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief,
                               max_attempts=3)
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t, 120)
    started = contracts.TaskStarted(task_id=t, attempt=row["attempt"],
                                    lease_token=row["lease_token"],
                                    executor_id="e1", session_ref="s1")
    assert apply_event(db, started, "m-start", s) == "applied"
    res = contracts.TaskResult(
        task_id=t, attempt=row["attempt"], lease_token=row["lease_token"],
        outcome="success",
        evidence={"passed": True, "checks": [
            {"check": "run", "cmd": "echo x", "exit": 0,
             "output_tail": "ok"}]},
        commit_sha="abc", branch=contracts.integration_branch(wf),
        changed_files=["src/feature.py"], session_ref="s1")
    assert apply_event(db, res, "m-result", s) == "applied"
    return wf


def _record_conflicts(db, wf, conflicts):
    """Record a merge-conflict event the way the conflict handler does
    (``conflicted`` key), on top of the completion path's needs_landing
    transition."""
    repo_events.append_event(
        db, "workflow", wf, "error",
        f"merge into main failed (conflicts: {', '.join(conflicts)})",
        data={"conflicted": list(conflicts),
              "detail": "\n".join(f"CONFLICT (content): Merge conflict in "
                                  f"{p}" for p in conflicts)})


def _followups(db, wf):
    out = []
    for t in repo_tasks.list_tasks(db, wf):
        try:
            brief = json.loads(t["brief_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(brief, dict) and (
                brief.get("task_kind") == dispatch.LANDING_FOLLOWUP_KIND):
            out.append(t)
    return out


# ------------------------------------------------- the status payload (a)


def test_status_payload_exposes_needs_landing_for_green_unmerged_workflow(db):
    """(a) A workflow that went green but could not be proven on main is
    persisted as needs_landing, and its serialized status payload exposes
    needs_landing — distinct from both plain success and landed."""
    wf = _green_unmerged_workflow(db)
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "needs_landing"

    payload = contracts.workflow_status_payload(row["status"])
    assert payload["needs_landing"] is True
    assert payload["landed"] is False
    assert payload["success"] is True
    assert payload["status"] == "needs_landing"


def test_status_payload_distinguishes_the_three_green_outcomes():
    """landed, needs_landing and plain done all report success but are
    distinguishable in the payload; a non-green status reports success
    False. Conflicting paths and the merge commit ride along when the
    landing record carries them."""
    done = contracts.workflow_status_payload("done")
    landed = contracts.workflow_status_payload(
        contracts.WORKFLOW_LANDED,
        {"merge_commit": "deadbeef01", "base_ref": "main"})
    needs = contracts.workflow_status_payload(
        contracts.WORKFLOW_NEEDS_LANDING,
        {"conflicts": ["src/a.py"], "base_ref": "main"})

    assert (done["landed"], done["needs_landing"]) == (False, False)
    assert (landed["landed"], landed["needs_landing"]) == (True, False)
    assert (needs["landed"], needs["needs_landing"]) == (False, True)
    assert done["success"] and landed["success"] and needs["success"]
    assert needs["conflicting_paths"] == ["src/a.py"]
    assert landed["merge_commit"] == "deadbeef01"

    failed = contracts.workflow_status_payload("failed")
    assert failed["success"] is False
    assert failed["landed"] is False and failed["needs_landing"] is False


# ------------------------------------------------- the follow-up plan (b)


def test_landing_followup_plan_references_recorded_conflicting_paths(db):
    """(b) The follow-up plan a needs_landing workflow yields contains a
    landing task whose objective references the recorded conflicting paths
    and whose writable scope is exactly those paths plus the workflow's
    declared deliverable files."""
    wf = _green_unmerged_workflow(db, deliverables=["src/feature.py"],
                                  test_file="tests/unit/test_feature.py")
    _record_conflicts(db, wf, ["src/feature.py", "docs/guide.md"])

    plan = dispatch.landing_followup_plan(db, wf)
    assert plan is not None
    assert plan["landing"]["needs_landing"] is True

    entry = plan["tasks"][0]
    # the landing task references the recorded conflicting paths
    assert "src/feature.py" in entry["objective"]
    assert "docs/guide.md" in entry["objective"]
    # scope limited to the recorded conflicts + the workflow's deliverables
    assert set(entry["brief"]["writable"]) == {
        "src/feature.py", "docs/guide.md", "tests/unit/test_feature.py"}
    # the same list is declared as the follow-up's deliverables, so the
    # writable-glob gate validates it with the ordinary matcher
    assert entry["brief"]["deliverables"] == entry["brief"]["writable"]
    assert deliverable_scope.check_brief(entry["brief"]).status == \
        deliverable_scope.VALID
    # the verification proves the merge landed
    integ = contracts.integration_branch(wf)
    assert f"git merge-base --is-ancestor {integ} HEAD" in entry["brief"]["run"]


def test_landing_followup_plan_none_unless_needs_landing(db):
    """A plain-success workflow yields no follow-up: only needs_landing is
    actionable this way."""
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "done")
    assert dispatch.landing_followup_plan(db, wf) is None
    repo_workflows.set_status(db, wf, "landed")
    assert dispatch.landing_followup_plan(db, wf) is None


def test_dispatching_needs_landing_workflow_yields_landing_task(db):
    """dispatch_ready gives a needs_landing workflow its follow-up task and
    dispatches it in the same pass — no manually raised bespoke workflow."""
    wf = _green_unmerged_workflow(db, deliverables=["src/feature.py"])
    _record_conflicts(db, wf, ["src/feature.py", "docs/guide.md"])
    s = Settings(_env_file=None)

    dispatched = dispatch.dispatch_ready(db, None, s)

    followups = _followups(db, wf)
    assert len(followups) == 1
    task = followups[0]
    assert task["task_id"] in dispatched
    assert task["status"] == "dispatched"
    brief = json.loads(task["brief_json"])
    assert "src/feature.py" in brief["objective"]
    assert "docs/guide.md" in brief["objective"]
    assert set(brief["writable"]) == {"src/feature.py", "docs/guide.md"}


def test_followup_created_once_per_workflow(db):
    """The follow-up is minted exactly once: a second dispatch pass over the
    same needs_landing workflow never adds another."""
    wf = _green_unmerged_workflow(db)
    _record_conflicts(db, wf, ["src/feature.py"])
    s = Settings(_env_file=None)

    dispatch.dispatch_ready(db, None, s)
    dispatch.dispatch_ready(db, None, s)

    assert len(_followups(db, wf)) == 1


def test_landing_scope_orders_and_dedupes():
    """The follow-up scope is conflicts first, then deliverables, with
    duplicates and blanks dropped."""
    assert deliverable_scope.landing_scope(
        ["a.py", "b.py"], ["b.py", "c.py", "", None]) == ["a.py", "b.py",
                                                          "c.py"]
