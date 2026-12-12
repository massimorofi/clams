"""Self-improvement postmortem generation (the analyst prompt's evidence).

A workflow that finished with a completed/done status must not be analysed
against the '(no postmortem available)' placeholder when its own records can
speak: the per-task outcomes, the failures encountered and the files touched
are collected from ``tasks`` / ``task_attempts`` and rendered into the prompt
(:mod:`clams.improvements.postmortem`, wired through
:func:`clams.improvements.analyzer.analyze_workflow`).

Everything here runs on a migrated temp SQLite DB with a stubbed Claudio
client and an in-memory improvements store: no network, no Claudio, no Redis.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.improvements import analyzer
from clams.improvements import postmortem as workflow_postmortem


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
def _workflow(conn, workflow_id="wf-pm", status="done"):
    project_id = repo_projects.upsert_project(conn, "org/repo")
    wf = repo_workflows.create_workflow(conn, project_id, "adhoc",
                                        "ship the postmortem section",
                                        workflow_id=workflow_id)
    repo_workflows.set_status(conn, wf, status)
    return wf


def _task(conn, wf, seq, title, max_attempts=3):
    tid = repo_tasks.create_task(conn, wf, seq, title, f"objective {seq}",
                                 f"acceptance {seq}", {},
                                 max_attempts=max_attempts)
    repo_tasks.transition(conn, tid, "ready")
    return tid


def _attempt(conn, tid, *, outcome, gate_passed=False, changed_files=(),
             log_tail=""):
    """One full claim -> start -> result cycle; returns the updated row."""
    row = repo_tasks.claim_for_dispatch(conn, tid, 60)
    assert row is not None, "task must be claimable for dispatch"
    repo_tasks.on_started(conn, tid, row["attempt"], row["lease_token"],
                          "exec1", "sess1")
    result = {"evidence": {"ok": gate_passed, "checks": []},
              "changed_files": list(changed_files),
              "log_tail": log_tail}
    return repo_tasks.on_result(conn, tid, row["attempt"], row["lease_token"],
                                outcome, gate_passed, result)


def _rich_workflow(conn):
    """A done workflow with the full evidence shape:

    * ``t1`` succeeded on attempt 1, touching two files;
    * ``t2`` failed attempt 1 on the gate, then succeeded touching one file
      (a recovered failure that must stay visible);
    * ``t3`` exhausted its single attempt and ended ``failed`` with a log
      tail (a task-level failure record with ``error_log``).
    """
    wf = _workflow(conn)
    t1 = _task(conn, wf, 0, "add the collector module")
    _attempt(conn, t1, outcome="success", gate_passed=True,
             changed_files=["src/clams/improvements/postmortem.py",
                            "tests/test_self_improvement_postmortem.py"])
    t2 = _task(conn, wf, 1, "wire the analyzer prompt")
    _attempt(conn, t2, outcome="failed", gate_passed=False,
             log_tail="FAILED tests/unit/test_analyzer.py::test_prompt - boom")
    _attempt(conn, t2, outcome="success", gate_passed=True,
             changed_files=["src/clams/improvements/analyzer.py"])
    t3 = _task(conn, wf, 2, "ship the docs update", max_attempts=1)
    _attempt(conn, t3, outcome="failed", gate_passed=False,
             log_tail="docs build crashed: missing template")
    return wf, t1, t2, t3


def _analyze(conn, wf, **kwargs):
    client = StubClient(kwargs.pop("payload", "[]"))
    result = analyzer.analyze_workflow(conn, wf, StubSettings(),
                                       client=client, store=FakeStore(),
                                       **kwargs)
    assert result.error == ""
    assert len(client.calls) == 1, "exactly one consolidated analysis request"
    return result, client.calls[0][0]


# --------------------------------------------------------------- collectors
def test_collect_task_outcomes_covers_every_task_in_plan_order(db):
    conn = db
    wf, t1, t2, t3 = _rich_workflow(conn)

    outcomes = workflow_postmortem.collect_task_outcomes(conn, wf)

    assert [o["task_id"] for o in outcomes] == [t1, t2, t3]
    assert [o["status"] for o in outcomes] == ["success", "success", "failed"]
    assert outcomes[1]["title"] == "wire the analyzer prompt"


def test_collect_failures_records_task_failures_and_recovered_attempts(db):
    conn = db
    wf, t1, t2, t3 = _rich_workflow(conn)

    failures = workflow_postmortem.collect_failures(conn, wf)

    # t3 ended failed: one task-level record with its error_log ...
    task_failures = [f for f in failures if f["task_id"] == t3]
    assert len(task_failures) == 1
    assert task_failures[0]["label"] == "task failed"
    assert "docs build crashed: missing template" in task_failures[0]["error"]
    # ... and t2's failed-then-retried attempt 1 stays visible as one record.
    attempt_failures = [f for f in failures if f["task_id"] == t2]
    assert len(attempt_failures) == 1
    assert attempt_failures[0]["label"] == "attempt 1/gate"
    assert "boom" in attempt_failures[0]["error"]
    # t1 succeeded on its only attempt: nothing recorded for it.
    assert not [f for f in failures if f["task_id"] == t1]


def test_collect_changed_files_dedupes_across_results_and_attempts(db):
    conn = db
    wf, t1, t2, t3 = _rich_workflow(conn)

    files = workflow_postmortem.collect_changed_files(conn, wf)

    assert files == ["src/clams/improvements/postmortem.py",
                     "tests/test_self_improvement_postmortem.py",
                     "src/clams/improvements/analyzer.py"]


def test_paths_from_reads_both_placements_and_skips_the_omitted_note():
    raw = json.dumps({
        "changed_files": ["src/a.py", "2 files (list omitted)"],
        "evidence": {"changed_files": ["src/a.py", "src/b.py"]},
    })
    assert workflow_postmortem._paths_from(raw) == ["src/a.py", "src/b.py"]
    assert workflow_postmortem._paths_from("not json") == []
    assert workflow_postmortem._paths_from("") == []


# ---------------------------------------------------------------- rendering
def test_generate_postmortem_renders_the_three_evidence_sections(db):
    conn = db
    wf, t1, t2, t3 = _rich_workflow(conn)

    text = workflow_postmortem.generate_postmortem(conn, wf)

    assert "### Task outcomes" in text
    assert f"{t1}" in text and "success" in text
    assert f"{t3}" in text and "failed" in text
    assert "### Failures encountered" in text
    assert "docs build crashed: missing template" in text
    assert "boom" in text
    assert "### Files touched" in text
    assert "src/clams/improvements/analyzer.py" in text
    assert "(no postmortem available)" not in text


def test_generate_postmortem_is_empty_when_there_is_nothing_reportable(db):
    conn = db
    wf = _workflow(conn, "wf-empty")
    assert workflow_postmortem.generate_postmortem(conn, wf) == ""
    assert workflow_postmortem.generate_postmortem(conn, "wf-never-existed") == ""
    assert workflow_postmortem.render_postmortem([], [], []) == ""


# ------------------------------------------------------- prompt integration
def test_completed_workflow_prompt_has_the_generated_postmortem(db):
    """The acceptance: the built analyst prompt carries the task outcome
    statuses, the failure details and the touched file paths, and never the
    placeholder."""
    conn = db
    wf, t1, t2, t3 = _rich_workflow(conn)

    result, prompt = _analyze(conn, wf)

    assert result.error == ""
    assert "(no postmortem available)" not in prompt
    assert "### Task outcomes" in prompt
    assert "success" in prompt and "failed" in prompt
    assert "### Failures encountered" in prompt
    assert "docs build crashed: missing template" in prompt
    assert "boom" in prompt
    assert "### Files touched" in prompt
    assert "src/clams/improvements/postmortem.py" in prompt
    assert "src/clams/improvements/analyzer.py" in prompt
    # the evidence is inside the prompt's postmortem section
    section = prompt.split("## Postmortem report", 1)[1]
    assert "### Task outcomes" in section


def test_completed_workflow_without_records_keeps_the_placeholder(db):
    """Nothing reportable -> '' -> the graceful placeholder survives."""
    conn = db
    wf = _workflow(conn, "wf-nothing")

    _, prompt = _analyze(conn, wf)

    assert "(no postmortem available)" in prompt


def test_explicit_postmortem_text_is_not_overridden_by_generation(db):
    """A caller-provided postmortem always wins over the records-derived one."""
    conn = db
    wf, *_ = _rich_workflow(conn)

    _, prompt = _analyze(conn, wf, postmortem_text="EXPLICIT REPORT TEXT")

    assert "EXPLICIT REPORT TEXT" in prompt
    assert "### Task outcomes" not in prompt
    assert "(no postmortem available)" not in prompt


def test_generator_injection_point_overrides_and_degrades_safely(db,
                                                                 monkeypatch):
    conn = db
    wf = _workflow(conn, "wf-injected")
    monkeypatch.setattr(analyzer, "postmortem_generator",
                        lambda c, w: "INJECTED POSTMORTEM")

    _, prompt = _analyze(conn, wf)
    assert "INJECTED POSTMORTEM" in prompt
    assert "(no postmortem available)" not in prompt

    def _boom(c, w):
        raise RuntimeError("generator down")

    monkeypatch.setattr(analyzer, "postmortem_generator", _boom)
    _, prompt = _analyze(conn, wf)
    assert "(no postmortem available)" in prompt
    assert "INJECTED POSTMORTEM" not in prompt


@pytest.mark.parametrize("status", ["failed", "cancelled", "running"])
def test_only_completed_statuses_trigger_generation(db, status):
    """The generation gate is the workflow status: a terminal-but-not-done
    workflow keeps the placeholder even with full task records."""
    conn = db
    wf = _workflow(conn, f"wf-{status}", status=status)
    _task(conn, wf, 0, "a task that never ran")

    _, prompt = _analyze(conn, wf)

    assert "(no postmortem available)" in prompt


def test_analyzer_exposes_the_completed_status_gate():
    assert analyzer.COMPLETED_STATUSES == workflow_postmortem.COMPLETED_STATUSES
    assert workflow_postmortem.COMPLETED_STATUSES == ("done", "completed")
    assert analyzer._is_completed_workflow({"status": "done"})
    assert analyzer._is_completed_workflow({"status": "COMPLETED"})
    assert not analyzer._is_completed_workflow({"status": "failed"})
    assert not analyzer._is_completed_workflow(None)


def test_existing_sections_intact_with_pattern_summary(db):
    """The new failure-pattern section is additive: a failure-rich workflow
    still renders the original outcome and files sections unchanged."""
    conn = db
    wf, t1, t2, t3 = _rich_workflow(conn)

    text = workflow_postmortem.generate_postmortem(conn, wf)

    assert "### Task outcomes" in text
    assert "### Files touched" in text
    assert "src/clams/improvements/analyzer.py" in text
    assert "### Failure pattern summary" in text
    assert "### Failures encountered" in text