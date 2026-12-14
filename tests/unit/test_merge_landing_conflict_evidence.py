"""Merge-landing: a conflict-resolution task records HOW it resolved the merge.

The merge-landing workflow (clams.planner.review) answers a conflicted
automatic merge with a pre-planned single-task resolution workflow whose
agent performs the merge as gate-checked task work. The gate proved *that*
the merge landed (ancestor check + no conflict markers + clean tree); what
actually conflicted, how each file was resolved, and which verification
commands were re-run afterwards lived only in the session transcript.

Now the resolution objective instructs the executor to emit a structured
``MERGE_RESOLUTION:`` JSON line (contracts.MergeResolutionReport), the
runner parses it into the task result's evidence, and the planner persists
it in ``tasks.result_json["evidence"]["merge_resolution"]`` alongside the
rest of the result.

Selector note: the gate runs ``pytest -k merge-landing``; hyphens cannot
appear in Python identifiers, so the parametrize ids below carry the
``merge-landing`` selector into the test ids.
"""
from __future__ import annotations

import inspect
import json

import pytest

from clams import contracts
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.executor import runner
from clams.executor.runner import parse_merge_resolution
from clams.planner.review import apply_event, enqueue_conflict_resolution

SELECTOR = "merge-landing"

CONFLICTED = ["docker-compose.yml", "frontend/src/App.tsx"]
REPORT = {
    "conflicted_files": CONFLICTED,
    "resolutions": [
        {"file": "docker-compose.yml",
         "approach": "kept base's new gateway env block and the workflow's "
                     "telegram service under one services key"},
        {"file": "frontend/src/App.tsx",
         "approach": "merged both import lists and placed the workflow's new "
                     "route after base's nav entry"},
    ],
    "verification_commands": [
        "pytest tests/unit/test_merge_conflict_flow.py",
        "npm test -- merge-landing",
    ],
}
AGENT_FINAL = (
    "Merge concluded: both sides preserved, no conflict markers, tree clean.\n"
    "MERGE_RESOLUTION: " + json.dumps(REPORT) + "\n"
    "All verification commands passed.")

FIELDS = ["conflicted_files", "resolutions", "verification_commands"]


def _done_workflow(db):
    """A finished workflow whose automatic merge into main conflicted."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "g",
                                        gh_issue_number=42)
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
    repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief)
    repo_workflows.set_status(db, wf, "done")
    return wf


def _resolution_task(db, s):
    """Create the conflict-resolution workflow and return its single task
    dispatched and started: (task_id, attempt, lease_token)."""
    wf = _done_workflow(db)
    wf2 = enqueue_conflict_resolution(
        db, wf, repo_workflows.get_workflow(db, wf), s,
        conflicted=CONFLICTED,
        detail="CONFLICT (content): Merge conflict in docker-compose.yml")
    assert wf2 is not None
    t = repo_tasks.list_tasks(db, wf2)[0]["task_id"]
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t, 120)
    started = contracts.TaskStarted(task_id=t, attempt=row["attempt"],
                                    lease_token=row["lease_token"],
                                    executor_id="e1", session_ref="s1")
    assert apply_event(db, started, "m-start", s) == "applied"
    return t, row["attempt"], row["lease_token"]


# ---------------------------------------------------------------- prompt

@pytest.mark.parametrize("field", FIELDS,
                         ids=[f"{SELECTOR}-prompt-{f}" for f in FIELDS])
def test_resolution_prompt_instructs_executor_to_emit_field(db, field):
    """The merge-landing prompt text tells the executor to report each of
    the three fields in the structured MERGE_RESOLUTION line."""
    wf = _done_workflow(db)
    wf2 = enqueue_conflict_resolution(
        db, wf, repo_workflows.get_workflow(db, wf), Settings(_env_file=None),
        conflicted=CONFLICTED,
        detail="CONFLICT (content): Merge conflict in docker-compose.yml")
    objective = json.loads(
        repo_tasks.list_tasks(db, wf2)[0]["brief_json"])["objective"]
    assert "MERGE_RESOLUTION:" in objective
    assert field in objective
    # the per-file resolution entry names both halves of (b)
    if field == "resolutions":
        assert '"file"' in objective and '"approach"' in objective


# ---------------------------------------------------------------- parsing

def test_parse_merge_resolution_extracts_three_fields():
    """The executor parses the agent's report line into the schema: the
    conflicted-file list, the per-file resolution notes, and the
    verification-command list."""
    parsed = parse_merge_resolution(AGENT_FINAL)
    assert parsed == REPORT
    assert contracts.MergeResolutionReport.model_validate(parsed)


def test_parse_merge_resolution_absent_line_is_none():
    assert parse_merge_resolution("merged everything, all green") is None
    assert parse_merge_resolution("") is None


def test_parse_merge_resolution_malformed_is_none_not_crash():
    # broken json / wrong types must not sink the result — the gate is what
    # proves the merge landed; the report is the audit trail
    assert parse_merge_resolution("MERGE_RESOLUTION: {not json") is None
    assert parse_merge_resolution(
        'MERGE_RESOLUTION: {"conflicted_files": "not-a-list"}') is None


def test_runner_wires_report_into_evidence():
    """Static pin: the parsed report actually lands in the task result's
    evidence (the module that builds the result must reference the key the
    planner persists)."""
    src = inspect.getsource(runner)
    assert 'evidence["merge_resolution"] = report' in src


# ---------------------------------------------------------------- round-trip

@pytest.mark.parametrize("field", FIELDS,
                         ids=[f"{SELECTOR}-roundtrip-{f}" for f in FIELDS])
def test_conflict_resolution_result_round_trips(db, field):
    """A merge-landing conflict-resolution task result captures and
    round-trips one field end to end: agent final text -> runner parse ->
    TaskResult over the bus wire -> planner apply_event -> result_json."""
    s = Settings(_env_file=None)
    t, a, tok = _resolution_task(db, s)
    report = parse_merge_resolution(AGENT_FINAL)
    assert report is not None
    evidence = {"passed": True, "checks": [
        {"check": "run", "cmd": "git merge-base --is-ancestor integ HEAD",
         "exit": 0, "output_tail": ""}],
        "merge_resolution": report}
    msg = contracts.TaskResult(task_id=t, attempt=a, lease_token=tok,
                               outcome="success", evidence=evidence,
                               commit_sha="abc123", branch="clams/resolve",
                               session_ref="s1")
    # bus round-trip: the structured report survives dump -> parse
    msg = contracts.parse_message(contracts.dump_message(msg))
    assert msg.evidence["merge_resolution"][field] == REPORT[field]
    assert apply_event(db, msg, "m-result", s) == "applied"
    row = repo_tasks.get_task(db, t)
    assert row["status"] == "success"
    persisted = json.loads(row["result_json"])
    assert persisted["evidence"]["merge_resolution"][field] == REPORT[field]
