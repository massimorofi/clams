"""The planner runs one session per workflow (reused across replans), and a
brief whose capsule is over ``context_max_wire_bytes`` ships ``context_ref``
with ``context_capsule`` null."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from clams import contracts                                 # noqa: E402
from clams.config import Settings                           # noqa: E402
from clams.db import repo_tasks, repo_workflows             # noqa: E402
from clams.planner.dispatch import build_dispatch_brief     # noqa: E402
from clams.planner.plan import plan_workflow                # noqa: E402

PLAN = {"tasks": [{"title": "T1", "objective": "do the thing",
                   "acceptance": "a file exists", "run": ["pytest -q"],
                   "writable": ["src/**"], "forbidden": [],
                   "depends_on": []}]}


class Resp:
    def __init__(self, out: str) -> None:
        self.final_output = out


class FakePlanner:
    """Fake Claudio planning client: records the session id of every call."""

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    def chat(self, message, session_id=None, approval_mode=None,
             timeout=None) -> Resp:
        self.calls.append({"message": message, "session_id": session_id,
                           "approval_mode": approval_mode})
        return Resp(json.dumps(self.payload))


def _settings(tmp_path, **over) -> Settings:
    kw = dict(_env_file=None, heartbeat_interval_s=1,
              executor_alive_interval_s=0, work_root=str(tmp_path / "work"),
              claudio_workspace_root=str(tmp_path / "work"),
              executor_capacity=1, db_path=str(tmp_path / "c.db"),
              max_plan_tasks=6, context_max_wire_bytes=6144)
    kw.update(over)
    return Settings(**kw)


def _workflow(conn, *, summary=""):
    conn.execute("INSERT INTO projects(project_id, repo) VALUES(1,'o/r')")
    repo_workflows.create_workflow(conn, 1, "adhoc", "do the thing",
                                   workflow_id="wf-p")
    conn.execute("UPDATE workflows SET context_summary=? WHERE workflow_id='wf-p'",
                 (summary,))
    conn.commit()


def test_planner_session_is_non_null_and_reused_across_replans(db, tmp_path):
    settings = _settings(tmp_path)
    _workflow(db)
    fake = FakePlanner(PLAN)

    assert plan_workflow(db, fake, settings, "wf-p", "o/r") == "running"
    first = fake.calls[0]["session_id"]
    assert first

    # a replan continues the same design conversation
    fake2 = FakePlanner(PLAN)
    assert plan_workflow(db, fake2, settings, "wf-p", "o/r") == "running"
    assert fake2.calls[0]["session_id"] == first

    assert repo_workflows.get_workflow(db, "wf-p")["session_ref"] == first
    msgs = [r["message"] for r in db.execute(
        "SELECT message FROM events WHERE scope='workflow' AND ref='wf-p'"
        " ORDER BY event_id")]
    assert any(m.startswith("objective: do the thing") for m in msgs)
    assert any(m.startswith("plan: T1") for m in msgs)


def test_planner_prefers_capsule_and_falls_back_to_text_summary(db, tmp_path):
    settings = _settings(tmp_path)
    _workflow(db, summary="## Workflow\nrepo o/r\n\n## Previous failure\n- gate x\n")
    fake = FakePlanner(PLAN)
    plan_workflow(db, fake, settings, "wf-p", "o/r")
    # first plan has no prior tasks: no context block at all
    assert "## Workflow context" not in fake.calls[0]["message"]

    fake2 = FakePlanner(PLAN)
    plan_workflow(db, fake2, settings, "wf-p", "o/r")
    assert "## Workflow context" in fake2.calls[0]["message"]

    # with no capsule the legacy per-task text summary is the fallback
    db.execute("UPDATE workflows SET context_summary=NULL WHERE workflow_id='wf-p'")
    db.commit()
    fake3 = FakePlanner(PLAN)
    plan_workflow(db, fake3, settings, "wf-p", "o/r")
    assert "## Workflow context" not in fake3.calls[0]["message"]
    assert "[pending] T1" in fake3.calls[0]["message"]


def _ready_task(conn, tmp_path):
    brief = {
        "schema_version": contracts.SCHEMA_VERSION, "objective": "do the thing",
        "acceptance": "a file exists", "run": ["pytest -q"],
        "writable": ["src/**"], "forbidden": [], "repo": "o/r",
        "base_ref": "main", "max_turns": 5}
    tid = repo_tasks.create_task(conn, "wf-p", 9, "T9", "side task",
                                 "acc", brief, depends_on=[], max_attempts=3)
    conn.execute("UPDATE tasks SET status='ready' WHERE task_id=?", (tid,))
    conn.commit()
    return repo_tasks.claim_for_dispatch(conn, tid, 60)


def test_oversized_capsule_ships_context_ref_with_capsule_null(db, tmp_path):
    settings = _settings(tmp_path, context_max_wire_bytes=6144)
    _workflow(db, summary="## Workflow\n" + "y" * 9000)
    claimed = _ready_task(db, tmp_path)

    brief = build_dispatch_brief(db, claimed, settings)

    assert brief["context_capsule"] is None
    assert brief["context_ref"] == "ctx:wf-p"
    assert contracts.Brief(**brief).context_capsule is None


def test_small_capsule_ships_inline(db, tmp_path):
    settings = _settings(tmp_path, context_max_wire_bytes=6144)
    summary = "## Workflow\nrepo o/r\n\n## Previous failure\n- gate x\n"
    _workflow(db, summary=summary)
    claimed = _ready_task(db, tmp_path)

    brief = build_dispatch_brief(db, claimed, settings)

    assert brief["context_capsule"] == summary.strip()
    assert brief.get("context_ref") is None
