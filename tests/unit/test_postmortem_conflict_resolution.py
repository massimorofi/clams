"""Postmortems for merge-landing workflows report the conflict resolution.

A merge-landing conflict-resolution task records HOW it resolved the merge:
the files that actually conflicted, the per-file resolution notes and the
post-resolution verification commands land in
``tasks.result_json["evidence"]["merge_resolution"]`` (the executor parses the
agent's ``MERGE_RESOLUTION:`` line — clams.executor.runner
.parse_merge_resolution, contracts.MergeResolutionReport).

The postmortem generation now reads that evidence
(:mod:`clams.improvements.postmortem`): a workflow that has it renders a
``### Conflict resolution`` section in place of the bare ``### Files
touched`` list, and the analyst prompt's feedback slot carries it instead of
the bare ``(no feedback available)`` placeholder
(:func:`clams.improvements.analyzer.analyze_workflow`). A workflow without
conflict evidence keeps the existing fallback rendering untouched.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from types import SimpleNamespace

from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.improvements import analyzer
from clams.improvements import postmortem as workflow_postmortem

CONFLICTED = ["docker-compose.yml", "frontend/src/App.tsx"]
RESOLUTIONS = [
    {"file": "docker-compose.yml",
     "approach": "kept base's gateway env block and the workflow's telegram "
                 "service under one services key"},
    {"file": "frontend/src/App.tsx",
     "approach": "merged both import lists and placed the workflow's new "
                 "route after base's nav entry"},
]
VERIFICATION = [
    "python -m pytest tests/unit/test_merge_conflict_flow.py",
    "npm test -- merge-landing",
]
REPORT = {
    "conflicted_files": CONFLICTED,
    "resolutions": RESOLUTIONS,
    "verification_commands": VERIFICATION,
}


# ------------------------------------------------------------------- stubs
@dataclass
class StubSettings:
    improvements_analysis_enabled: bool = True


class StubClient:
    """Records the prompt it was asked to answer; returns canned JSON."""

    def __init__(self, payload="[]"):
        self.payload = payload
        self.calls: list[tuple[str, dict]] = []

    def chat(self, message, **kwargs):
        self.calls.append((message, kwargs))
        return SimpleNamespace(run_id="r1", session_id="s1",
                               final_output=self.payload, usage={})


class FakeStore:
    """In-memory stand-in for ``clams.db.repo_improvements``."""

    def __init__(self):
        self.rows: list[dict] = []

    def insert_proposal(self, conn, title, kind, target, source, fingerprint,
                        *, workflow_id="", detail="", evidence=(), **extra):
        self.rows.append({"title": title, "workflow_id": workflow_id})
        return f"p{len(self.rows)}"

    def list_proposals(self, conn, status=None, limit=200):
        return [dict(r) for r in self.rows]


# ------------------------------------------------------------------ builders
def _workflow(conn, workflow_id="wf-merge-landing"):
    """A running workflow; the caller finishes it after seeding its tasks."""
    project_id = repo_projects.upsert_project(conn, "org/repo")
    wf = repo_workflows.create_workflow(conn, project_id, "adhoc",
                                        "land the merge into main",
                                        workflow_id=workflow_id)
    repo_workflows.set_status(conn, wf, "running")
    return wf


def _finished_task(conn, wf, seq, *, merge_resolution=None):
    """One task run claim -> start -> success through the repo layer, so its
    ``result_json`` is persisted exactly as the planner persists a real
    result; ``merge_resolution`` lands under ``evidence`` like the executor
    writes it."""
    tid = repo_tasks.create_task(conn, wf, seq, f"task {seq}",
                                 f"objective {seq}", f"acceptance {seq}", {})
    repo_tasks.transition(conn, tid, "ready")
    row = repo_tasks.claim_for_dispatch(conn, tid, 60)
    assert row is not None, "task must be claimable for dispatch"
    repo_tasks.on_started(conn, tid, row["attempt"], row["lease_token"],
                          "exec1", "sess1")
    evidence = {"passed": True, "checks": [],
                "changed_files": ["src/clams/planner/review.py"]}
    if merge_resolution is not None:
        evidence["merge_resolution"] = merge_resolution
    repo_tasks.on_result(conn, tid, row["attempt"], row["lease_token"],
                         "success", True,
                         {"evidence": evidence,
                          "changed_files": ["src/clams/planner/review.py"]})
    return tid


def _merge_landing_workflow(conn):
    """A done merge-landing workflow whose single task recorded the
    conflict-resolution report."""
    wf = _workflow(conn)
    _finished_task(conn, wf, 0, merge_resolution=REPORT)
    repo_workflows.set_status(conn, wf, "done")
    return wf


def _plain_workflow(conn):
    """A done workflow with task evidence but no conflict-resolution record —
    the fixture for the existing fallback rendering."""
    wf = _workflow(conn, "wf-plain")
    _finished_task(conn, wf, 0)
    repo_workflows.set_status(conn, wf, "done")
    return wf


def _analyze_prompt(conn, wf, **kwargs):
    """One analyze_workflow pass over *wf*; returns the prompt the stubbed
    Claudio client was asked to answer."""
    client = StubClient()
    result = analyzer.analyze_workflow(conn, wf, StubSettings(),
                                       client=client, store=FakeStore(),
                                       **kwargs)
    assert result.error == ""
    assert len(client.calls) == 1
    return client.calls[0][0]


# ---------------------------------------------------------------- collectors
def test_collect_merge_resolutions_reads_the_task_evidence(db):
    wf = _merge_landing_workflow(db)
    records = workflow_postmortem.collect_merge_resolutions(db, wf)
    assert len(records) == 1
    rec = records[0]
    assert rec["conflicted_files"] == CONFLICTED
    assert rec["resolutions"] == RESOLUTIONS
    assert rec["verification_commands"] == VERIFICATION


def test_collect_merge_resolutions_is_empty_without_conflict_evidence(db):
    wf = _plain_workflow(db)
    assert workflow_postmortem.collect_merge_resolutions(db, wf) == []
    assert workflow_postmortem.collect_merge_resolutions(
        db, "wf-never-existed") == []


def test_merge_resolution_from_tolerates_malformed_payloads():
    # absent / broken / wrong-shaped evidence never yields a record
    assert workflow_postmortem._merge_resolution_from("") is None
    assert workflow_postmortem._merge_resolution_from("not json") is None
    assert workflow_postmortem._merge_resolution_from(
        json.dumps({"evidence": {}})) is None
    assert workflow_postmortem._merge_resolution_from(
        json.dumps({"evidence": {"merge_resolution": "nope"}})) is None
    assert workflow_postmortem._merge_resolution_from(
        json.dumps({"evidence": {"merge_resolution": {}}})) is None
    # a partial record keeps what it has instead of vanishing
    partial = workflow_postmortem._merge_resolution_from(json.dumps(
        {"evidence": {"merge_resolution": {"conflicted_files": ["a.py"]}}}))
    assert partial == {"conflicted_files": ["a.py"],
                       "resolutions": [], "verification_commands": []}


# ----------------------------------------------------------------- rendering
def test_postmortem_renders_conflicted_files_resolutions_and_commands(db):
    """The required rendering test: a fixture whose task evidence includes
    conflicted files, per-file resolutions and verification commands renders
    all three into the postmortem's conflict-resolution section."""
    wf = _merge_landing_workflow(db)

    text = workflow_postmortem.generate_postmortem(db, wf)

    assert "### Conflict resolution" in text
    # (a) every conflicted file appears
    for path in CONFLICTED:
        assert path in text
    # (b) every per-file resolution: the file and how it was resolved
    for res in RESOLUTIONS:
        assert res["file"] in text
        assert res["approach"] in text
    # (c) every verification command that was run
    for cmd in VERIFICATION:
        assert cmd in text


def test_conflict_resolution_replaces_the_files_touched_section(db):
    """For a merge-landing workflow the conflict-resolution section replaces
    the bare 'files touched' output."""
    wf = _merge_landing_workflow(db)

    text = workflow_postmortem.generate_postmortem(db, wf)

    assert "### Conflict resolution" in text
    assert "### Files touched" not in text


def test_workflow_without_conflict_evidence_keeps_the_fallback_rendering(db):
    """The required fallback test: a fixture without conflict evidence still
    renders the existing fallbacks — the '### Files touched' section in the
    postmortem and '(no feedback available)' in the analyst prompt."""
    wf = _plain_workflow(db)

    text = workflow_postmortem.generate_postmortem(db, wf)
    assert "### Files touched" in text
    assert "src/clams/planner/review.py" in text
    assert "### Conflict resolution" not in text

    prompt = _analyze_prompt(db, wf, postmortem_text=text)
    assert "(no feedback available)" in prompt
    assert "### Conflict resolution" not in prompt


def test_conflict_evidence_replaces_the_feedback_placeholder(db):
    """With conflict evidence the analyst prompt carries the resolution
    record in the feedback slot instead of the bare placeholder."""
    wf = _merge_landing_workflow(db)
    text = workflow_postmortem.generate_postmortem(db, wf)

    prompt = _analyze_prompt(db, wf, postmortem_text=text)

    assert "(no feedback available)" not in prompt
    assert "### Conflict resolution" in prompt
    for cmd in VERIFICATION:
        assert cmd in prompt


def test_explicit_feedback_text_always_wins(db):
    """Only the gather path falls back to the conflict-resolution record;
    feedback the caller passes explicitly is never displaced."""
    wf = _merge_landing_workflow(db)

    prompt = _analyze_prompt(db, wf, feedback_text="user said: ship it")

    assert "user said: ship it" in prompt
    assert "(no feedback available)" not in prompt


# ------------------------------------------------------------- compatibility
def test_render_postmortem_signature_stays_backward_compatible():
    # the existing three-argument call shape (and the empty-workflow case)
    # renders exactly as before the conflict-resolution section existed
    assert workflow_postmortem.render_postmortem([], [], []) == ""
    out = workflow_postmortem.render_postmortem(
        [{"task_id": "t1", "title": "x", "status": "success"}], [], ["a.py"])
    assert "### Files touched" in out and "### Conflict resolution" not in out
