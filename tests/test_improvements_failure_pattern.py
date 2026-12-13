"""The improvements postmortem now rolls failures into a pattern summary.

The analyst prompt's per-workflow postmortem section used to show a flat list
of failures (and silently dropped any attempt that recorded neither an error
excerpt nor a failure class). It now keeps every failed/retried attempt and
prepends a ``### Failure pattern summary`` — "this workflow succeeded after 4
gate rejections and 2 transport retries" — placed before the flat list so it
survives the analyzer's tail truncation.

Builders mirror tests/test_self_improvement_postmortem.py; attempts are written
through ``repo_attempts.record_attempt`` (never a raw INSERT).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from types import SimpleNamespace

from clams.db import repo_attempts, repo_projects, repo_tasks, repo_workflows
from clams.improvements import analyzer
from clams.improvements import postmortem as workflow_postmortem


# ------------------------------------------------------------------- stubs
@dataclass
class StubSettings:
    improvements_analysis_enabled: bool = True


class StubClient:
    def __init__(self, payload="[]"):
        self.payload = payload
        self.calls: list[tuple[str, dict]] = []

    def chat(self, message, **kwargs):
        self.calls.append((message, kwargs))
        return SimpleNamespace(run_id="r1", session_id="s1",
                               final_output=self.payload, usage={})


class FakeStore:
    def __init__(self):
        self.rows: list[dict] = []

    def insert_proposal(self, conn, title, kind, target, source, fingerprint,
                        *, workflow_id="", detail="", evidence=(), **extra):
        self.rows.append({"title": title, "workflow_id": workflow_id})
        return f"p{len(self.rows)}"

    def list_proposals(self, conn, status=None, limit=200):
        return [dict(r) for r in self.rows]


# ------------------------------------------------------------------ builders
def _workflow(conn, wf_id="wf-pm", status="done"):
    pid = repo_projects.upsert_project(conn, "org/repo")
    wf = repo_workflows.create_workflow(conn, pid, "adhoc", "goal",
                                        workflow_id=wf_id)
    conn.execute("UPDATE workflows SET status=? WHERE workflow_id=?",
                 (status, wf_id))
    conn.commit()
    return wf


def _task(conn, wf, seq, title, status="success"):
    tid = repo_tasks.create_task(conn, wf, seq, title, f"objective {seq}",
                                 f"acceptance {seq}", {})
    conn.execute("UPDATE tasks SET status=? WHERE task_id=?", (status, tid))
    conn.commit()
    return tid


def _raw_attempt(conn, wf, tid, no, status, cls, excerpt):
    repo_attempts.record_attempt(conn, task_id=tid, workflow_id=wf,
                                 attempt_no=no, status=status,
                                 failure_class=cls, error_excerpt=excerpt)
    conn.commit()


# ------------------------------------------------------------- collect_failures
def test_attempt_without_detail_is_no_longer_dropped(db):
    wf = _workflow(db)
    t = _task(db, wf, 0, "t", "success")
    _raw_attempt(db, wf, t, 1, "failed", "", "")
    fails = workflow_postmortem.collect_failures(db, wf)
    assert len(fails) == 1
    f = fails[0]
    assert f["label"] == "attempt 1/unclassified"
    assert f["error"] == "no failure detail recorded"
    assert f["fclass"] == "unclassified"
    assert f["recovered"] is True


# ----------------------------------------------------------- summarize_failures
def test_summarize_failures_counts_by_class_recovered_terminal():
    fails = [
        {"task_id": "a", "fclass": "gate", "recovered": True},
        {"task_id": "a", "fclass": "exec", "recovered": True},
        {"task_id": "b", "fclass": "gate", "recovered": True},
        {"task_id": "c", "fclass": "task", "recovered": False},
    ]
    s = workflow_postmortem.summarize_failures(fails)
    assert s == {"total": 4, "by_class": {"exec": 1, "gate": 2},
                 "recovered": 3, "terminal": 1, "retried_tasks": 2}
    assert list(s["by_class"]) == sorted(s["by_class"])


# --------------------------------------------------------------- render section
def test_render_includes_failure_pattern_section(db):
    wf = _workflow(db)
    t1 = _task(db, wf, 0, "t1", "success")
    _raw_attempt(db, wf, t1, 1, "failed", "gate", "g1")
    _raw_attempt(db, wf, t1, 2, "failed", "gate", "g2")
    _task(db, wf, 1, "t2", "failed")
    text = workflow_postmortem.generate_postmortem(db, wf)
    assert "### Failure pattern summary" in text
    assert "gate x2" in text
    assert "1 task(s) ended failed/blocked" in text


def test_pattern_section_before_failures_list(db):
    wf = _workflow(db)
    t = _task(db, wf, 0, "t", "success")
    _raw_attempt(db, wf, t, 1, "failed", "gate", "g")
    text = workflow_postmortem.generate_postmortem(db, wf)
    assert text.index("### Failure pattern summary") < \
        text.index("### Failures encountered")


def test_done_workflow_with_only_recovered_failures_renders_pattern(db):
    wf = _workflow(db, status="done")
    t = _task(db, wf, 0, "t", "success")
    _raw_attempt(db, wf, t, 1, "failed", "exec", "crash")
    text = workflow_postmortem.generate_postmortem(db, wf)
    assert text != ""
    assert "### Failure pattern summary" in text
    assert "recovered" in text


def test_pattern_counts_all_failures_when_list_capped(db):
    wf = _workflow(db)
    t = _task(db, wf, 0, "t", "success")
    for i in range(1, 16):
        _raw_attempt(db, wf, t, i, "failed", "exec", f"e{i}")
    text = workflow_postmortem.generate_postmortem(db, wf)
    section = text.split("### Failures encountered", 1)[1]
    bullets = [ln for ln in section.splitlines() if ln.startswith("- ")]
    assert len(bullets) == workflow_postmortem.MAX_FAILURES
    assert "showing 12 of 15" in text


def test_pattern_section_deterministic(db):
    wf = _workflow(db)
    t = _task(db, wf, 0, "t", "success")
    _raw_attempt(db, wf, t, 1, "failed", "gate", "g1")
    _raw_attempt(db, wf, t, 2, "failed", "gate", "g2")
    _raw_attempt(db, wf, t, 3, "failed", "exec", "e")
    a = workflow_postmortem.generate_postmortem(db, wf)
    b = workflow_postmortem.generate_postmortem(db, wf)
    assert a == b
    assert "exec x1, gate x2" in a


def test_clean_workflow_has_no_pattern_section(db):
    wf = _workflow(db)
    t = _task(db, wf, 0, "t", "success")
    _raw_attempt(db, wf, t, 1, "success", "", "")
    db.execute("UPDATE tasks SET result_json=? WHERE task_id=?",
               (json.dumps({"changed_files": ["src/x.py"]}), t))
    db.commit()
    text = workflow_postmortem.generate_postmortem(db, wf)
    assert "### Failure pattern summary" not in text
    assert "### Failures encountered" not in text
    assert "### Task outcomes" in text
    assert "### Files touched" in text


def test_cancelled_attempts_excluded(db):
    wf = _workflow(db)
    t = _task(db, wf, 0, "t", "success")
    _raw_attempt(db, wf, t, 1, "cancelled", "", "")
    fails = workflow_postmortem.collect_failures(db, wf)
    assert fails == []
    s = workflow_postmortem.summarize_failures(fails)
    assert s["total"] == 0 and s["recovered"] == 0


def test_malformed_attempt_payloads_degrade(db):
    wf = _workflow(db)
    t = _task(db, wf, 0, "t", "failed")
    _raw_attempt(db, wf, t, 1, "failed", "gate", "g")
    db.execute("UPDATE task_attempts SET checks_json='{oops' WHERE task_id=?",
               (t,))
    db.execute("UPDATE tasks SET result_json='nope' WHERE task_id=?", (t,))
    db.commit()
    assert isinstance(workflow_postmortem.collect_failures(db, wf), list)
    assert isinstance(workflow_postmortem.collect_changed_files(db, wf), list)
    assert isinstance(workflow_postmortem.generate_postmortem(db, wf), str)


# ----------------------------------------------------------- prompt integration
def test_prompt_carries_failure_pattern(db):
    wf = _workflow(db, status="done")
    t = _task(db, wf, 0, "t", "success")
    _raw_attempt(db, wf, t, 1, "failed", "exec", "crash")
    client = StubClient()
    result = analyzer.analyze_workflow(db, wf, StubSettings(), client=client,
                                       store=FakeStore())
    assert result.error == ""
    prompt = client.calls[0][0]
    assert "### Failure pattern summary" in prompt
    assert "(no postmortem available)" not in prompt


def test_explicit_postmortem_text_still_wins(db):
    wf = _workflow(db, status="done")
    t = _task(db, wf, 0, "t", "success")
    _raw_attempt(db, wf, t, 1, "failed", "exec", "crash")
    client = StubClient()
    analyzer.analyze_workflow(db, wf, StubSettings(), client=client,
                              store=FakeStore(), postmortem_text="EXPLICIT")
    prompt = client.calls[0][0]
    assert "### Failure pattern summary" not in prompt
    assert "EXPLICIT" in prompt
