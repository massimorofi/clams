"""Regression: the postmortem's 'Failures encountered' entries keep the gate's
failure text whole.

The rejection reaching the analyst prompt used to be clipped twice: the
``task_attempts.error_excerpt`` column stores only a bounded slice (the DB
layer clips it on write), and the renderer then trimmed every error to 300
characters with a trailing ellipsis and collapsed its whitespace — so a long
gate rejection arrived cut mid-sentence at both ends. The complete verdict
(the gate's actual rejection reason, the failed checks' captured output, and
the spill artifact link when the output was oversized) is persisted verbatim
in the attempt's ``result_json``; :mod:`clams.improvements.postmortem` now
reads that record and renders it untrimmed.
"""
from __future__ import annotations

from clams.db import repo_attempts, repo_projects, repo_tasks, repo_workflows
from clams.improvements import postmortem as workflow_postmortem


def _workflow(conn, wf_id="wf-longgate"):
    pid = repo_projects.upsert_project(conn, "org/repo")
    wf = repo_workflows.create_workflow(conn, pid, "adhoc", "goal",
                                        workflow_id=wf_id)
    conn.execute("UPDATE workflows SET status='done' WHERE workflow_id=?",
                 (wf_id,))
    conn.commit()
    return wf


def _task(conn, wf, seq, title, status):
    tid = repo_tasks.create_task(conn, wf, seq, title, f"objective {seq}",
                                 f"acceptance {seq}", {})
    conn.execute("UPDATE tasks SET status=? WHERE task_id=?", (status, tid))
    conn.commit()
    return tid


def _failures_section(text: str) -> str:
    """The '### Failures encountered' section body of a rendered postmortem."""
    return text.split("### Failures encountered", 1)[1].split("### ", 1)[0]


def _long_gate_message() -> str:
    """A gate rejection far over every old clip: >2000 chars, multi-line,
    distinctive head and tail, and doubled spaces that whitespace-collapsing
    would destroy."""
    lines = ["GATE REJECTION run: `python -m pytest tests/unit -x` exited 1"]
    for i in range(60):
        lines.append(f"FAILED tests/unit/test_{i}.py::test_{i} - "
                     f"AssertionError: expected   {i} but got {i * i}")
    lines.append("1 failed, 59 passed in 12.34s -- END OF GATE REJECTION")
    return "\n".join(lines)


def test_postmortem_preserves_full_gate_failure(db):
    """A gate failure message longer than the previous truncation limit must
    appear verbatim — no mid-word ellipsis, no clipped ends — in the
    'Failures encountered' section of the generated postmortem."""
    conn = db
    wf = _workflow(conn)
    # attempt 1 rejected by the gate, attempt 2 succeeded: the failed
    # attempt's record must carry the gate's full rejection
    tid = _task(conn, wf, 0, "fix the flaky gate", "success")

    gate_msg = _long_gate_message()
    assert len(gate_msg) > 2000

    verdict = {"outcome": "failed",
               "evidence": {"ok": False, "passed": False,
                            "reason": "run: `python -m pytest tests/unit -x` "
                                      "exited 1",
                            "checks": [{"check": "run", "ok": False, "exit": 1,
                                        "output_tail": gate_msg}]},
               "log_tail": "agent finished; the gate ran afterwards"}
    repo_attempts.record_attempt(
        conn, task_id=tid, workflow_id=wf, attempt_no=1, status="failed",
        failure_class="gate", checks=verdict["evidence"]["checks"],
        result=verdict, error_excerpt=gate_msg)
    conn.commit()

    # the excerpt column is a bounded slice: the old source could not have
    # rendered the message whole, which is why the verdict is read from
    # result_json instead
    stored = conn.execute(
        "SELECT error_excerpt FROM task_attempts "
        "WHERE task_id=? AND attempt_no=1", (tid,)).fetchone()[0]
    assert len(stored) < len(gate_msg)

    text = workflow_postmortem.generate_postmortem(conn, wf)
    section = _failures_section(text)

    assert gate_msg in section, "the full gate rejection must appear verbatim"
    assert "…" not in section, "no mid-word ellipsis may remain"
    # both ends intact (the old path clipped the tail at 300 chars and the
    # excerpt column had already clipped this slice's own head)
    assert gate_msg[:80] in section
    assert gate_msg[-80:] in section


def test_postmortem_links_full_attempt_transcript(db):
    """Oversized command output spills to an artifact; the entry keeps its
    bounded tail and the postmortem adds the link to the full transcript."""
    conn = db
    wf = _workflow(conn, "wf-spill")
    tid = _task(conn, wf, 0, "chatty suite", "success")

    artifact = "/work/.clams-output-spill/run0-abc123def456.txt"
    verdict = {"outcome": "failed",
               "evidence": {"ok": False, "passed": False,
                            "reason": "run: pytest exited 1",
                            "checks": [{"check": "run", "ok": False, "exit": 1,
                                        "output_tail": "bounded tail excerpt",
                                        "output_tail_truncated": True,
                                        "output_artifact": artifact}]},
               "log_tail": ""}
    repo_attempts.record_attempt(
        conn, task_id=tid, workflow_id=wf, attempt_no=1, status="failed",
        failure_class="gate", checks=verdict["evidence"]["checks"],
        result=verdict, error_excerpt="bounded tail excerpt")
    conn.commit()

    section = _failures_section(workflow_postmortem.generate_postmortem(conn, wf))
    assert "bounded tail excerpt" in section
    assert f"full output: {artifact}" in section
