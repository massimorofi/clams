"""A NEEDS_INPUT attempt keeps its workspace, and the human answer resumes the
same engine session on the same tree with an answer event plus a short capsule."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from clams import commands, contracts                       # noqa: E402
from clams.config import Settings                           # noqa: E402
from clams.db import repo_tasks, repo_workflows             # noqa: E402

SESSION = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SUMMARY = ("## Workflow\nrepo o/r goal: pick a scheme\n\n"
           "## Current task\n- [running] T1 attempt 1\n")


class Resp:
    def __init__(self, out: str) -> None:
        self.final_output = out
        self.usage: dict[str, int] = {}


class FakeClaudio:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def session_exists(self, session_id: str) -> bool:
        return bool(session_id)

    def chat(self, message, session_id=None, approval_mode=None,
             workspace_dir=None, timeout=None) -> Resp:
        self.calls.append({"message": message, "session_id": session_id,
                           "approval_mode": approval_mode,
                           "workspace_dir": workspace_dir})
        return Resp("finished after the answer")


def _settings(tmp_path, **over) -> Settings:
    kw = dict(_env_file=None, heartbeat_interval_s=1,
              executor_alive_interval_s=0, work_root=str(tmp_path / "work"),
              claudio_workspace_root=str(tmp_path / "work"),
              executor_capacity=1, db_path=str(tmp_path / "c.db"),
              context_max_wire_bytes=6144)
    kw.update(over)
    return Settings(**kw)


def _running_task(conn, tmp_path, *, summary=SUMMARY):
    conn.execute("INSERT INTO projects(project_id, repo) VALUES(1,'o/r')")
    repo_workflows.create_workflow(conn, 1, "adhoc", "pick a scheme",
                                   workflow_id="wf-q")
    conn.execute("UPDATE workflows SET context_summary=? WHERE workflow_id='wf-q'",
                 (summary,))
    brief = {
        "schema_version": contracts.SCHEMA_VERSION, "objective": "pick a scheme",
        "acceptance": "a decision is recorded", "run": ["pytest -q"],
        "writable": ["src/**"], "forbidden": [], "repo": "o/r",
        "base_ref": "main", "max_turns": 5}
    tid = repo_tasks.create_task(conn, "wf-q", 1, "T1", "pick a scheme",
                                 "a decision is recorded", brief, depends_on=[],
                                 max_attempts=3)
    conn.execute("UPDATE tasks SET attempt=1, status='waiting_input' WHERE task_id=?",
                 (tid,))
    conn.commit()
    ws = tmp_path / "wf-q"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "draft.py").write_text("# half finished\n")
    return tid, ws


def _events(conn, tid):
    return [r["message"] for r in conn.execute(
        "SELECT message FROM events WHERE scope='task' AND ref=? ORDER BY event_id",
        (tid,))]


def test_question_keeps_workspace_and_persists_session(db, tmp_path):
    settings = _settings(tmp_path)
    tid, ws = _running_task(db, tmp_path)

    res = commands.record_question(db, settings, task_id=tid, attempt=1,
                                   session_ref=SESSION, workspace=str(ws),
                                   question="which scheme?", options=["a", "b"])

    assert res["worktree_removed"] is False
    assert ws.is_dir() and (ws / "draft.py").exists()
    task = repo_tasks.get_task(db, tid)
    assert task["session_ref"] == SESSION
    brief = json.loads(task["brief_json"])
    assert brief["session_ref"] == SESSION
    assert brief["workspace"] == str(ws)
    wf = repo_workflows.get_workflow(db, "wf-q")
    assert wf["session_ref"] == SESSION
    assert wf["workspace_path"] == str(ws)
    assert any(m.startswith("question (attempt 1)") for m in _events(db, tid))


def test_answer_requeues_on_stored_session_with_capsule(db, tmp_path):
    settings = _settings(tmp_path)
    tid, ws = _running_task(db, tmp_path)
    commands.record_question(db, settings, task_id=tid, attempt=1,
                             session_ref=SESSION, workspace=str(ws),
                             question="which scheme?")

    out = commands.requeue_after_answer(db, settings, task_id=tid,
                                        answer="use scheme b")

    assert out["session_ref"] == SESSION
    assert repo_tasks.get_task(db, tid)["status"] == "ready"
    assert repo_tasks.get_task(db, tid)["attempt"] == 1
    brief = contracts.Brief(**json.loads(
        repo_tasks.get_task(db, tid)["brief_json"]))
    assert brief.answer == "use scheme b"
    assert brief.session_ref == SESSION
    assert brief.workspace == str(ws)
    assert brief.context_capsule == SUMMARY.strip()
    assert brief.context_ref is None
    assert any(m.startswith("answer: use scheme b") for m in _events(db, tid))

    fake = FakeClaudio()
    fu = commands.answer_followup(db, fake, task_id=tid)
    assert fu["session_ref"] == SESSION
    assert fake.calls[0]["session_id"] == SESSION
    assert fake.calls[0]["workspace_dir"] == str(ws)
    assert "use scheme b" in fake.calls[0]["message"]


def test_oversized_capsule_ships_as_context_ref(db, tmp_path):
    settings = _settings(tmp_path, context_max_wire_bytes=6144)
    tid, ws = _running_task(db, tmp_path, summary="## Workflow\n" + "x" * 9000)
    commands.record_question(db, settings, task_id=tid, attempt=1,
                             session_ref=SESSION, workspace=str(ws))

    out = commands.requeue_after_answer(db, settings, task_id=tid, answer="b")

    assert out["context_capsule"] is None
    assert out["context_ref"] == "ctx:wf-q"
    brief = contracts.Brief(**json.loads(
        repo_tasks.get_task(db, tid)["brief_json"]))
    assert brief.context_capsule is None
    assert brief.context_ref == "ctx:wf-q"


def test_ship_capsule_boundary():
    cap, ref = commands.ship_capsule("a" * 100, 100, workflow_id="w")
    assert (cap, ref) == ("a" * 100, None)
    cap, ref = commands.ship_capsule("a" * 101, 100, workflow_id="w")
    assert cap is None and ref == "ctx:w"
    assert commands.ship_capsule("", 100) == (None, None)
