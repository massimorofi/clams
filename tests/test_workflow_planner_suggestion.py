"""planner_suggestion: the Planner's 'how to move forward' at the block.

When a workflow transitions to 'blocked', the recorded ``block_reason``
(blocking step id + cause) is handed back to the Planner, which reviews the
blocking issue and produces a short suggestion of how to move forward. The
output is stored on the workflow record as ``planner_suggestion``, alongside
the block reason it was generated from, and served on the workflow detail.

The Planner call is stubbed at its single seam
(``clams.planner.suggestion.resolve_client``; an explicitly passed client —
the one ``plan_workflow`` already holds — wins). These tests drive the real
blocked transitions (stranded-task review and plan-validation failure) and
pin the persisted column, the prompt content (the block reason reaches the
Planner), the API projection, and the best-effort contract: a failing or
unconfigured Planner never disturbs the blocked transition.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.claudio_client import ChatResponse
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner import review as review_mod
from clams.planner import suggestion as suggest_mod
from clams.planner.plan import plan_workflow

TOKEN = "test-token"

GOOD_PLAN = json.dumps({"tasks": [
    {"title": "add module", "objective": "create mod.py",
     "acceptance": "mod.py exists", "run": ["test -f mod.py && echo ok"],
     "writable": ["*.py"], "forbidden": [], "depends_on": []},
]})


class StubPlanner:
    """Stands in for the ClaudioClient the suggestion path builds."""

    def __init__(self, reply="Answer the open question, then retry t2."):
        self.reply = reply
        self.prompts = []

    def chat(self, message, **kw):
        self.prompts.append(message)
        return ChatResponse(run_id="r", session_id="s",
                            final_output=self.reply, usage={})


@pytest.fixture()
def api_db(tmp_path):
    """One migrated DB shared by the direct repo handle and the API client."""
    path = str(tmp_path / "planner_suggestion.db")
    from clams.db import connect, migrate
    conn = connect(path)
    migrate(conn)
    yield conn
    conn.close()


@pytest.fixture()
def stub_planner(monkeypatch):
    """Stub the Planner call at its seam; explicit clients still win."""
    fake = StubPlanner()
    monkeypatch.setattr(suggest_mod, "resolve_client",
                        lambda settings, explicit=None: explicit or fake)
    return fake


def _workflow_detail(conn, workflow_id):
    """GET /api/v1/workflows/{id} — the exact payload the UI renders."""
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        r = c.get(f"/api/v1/workflows/{workflow_id}")
        assert r.status_code == 200
        return r.json()


def _strand_one_task(db):
    """A workflow whose second task is blocked; review blocks the workflow.

    Returns (workflow_id, blocked_task_id). t1 succeeds, t2 ends 'blocked'
    (question-expiry shape: no gate result), so every task is terminal and
    ``review_workflow`` takes the stranded -> blocked branch.
    """
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "ship the thing")
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r"}
    t1 = repo_tasks.create_task(db, wf, 1, "done task", "o", "a", brief)
    t2 = repo_tasks.create_task(db, wf, 2, "stuck task", "o", "a", brief)
    for st in ("ready", "dispatched", "running", "success"):
        repo_tasks.transition(db, t1, st)
    repo_tasks.transition(db, t2, "blocked")
    term = review_mod.review_workflow(db, wf, s)
    if term is not None:
        review_mod.review_side_effects(db, wf, s, term)
    return wf, t2


def test_blocked_transition_populates_planner_suggestion(api_db, stub_planner):
    """The blocked transition invokes the Planner with the block_reason and
    stores its output as planner_suggestion on the workflow record."""
    wf, t2 = _strand_one_task(api_db)
    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "blocked"
    assert row["planner_suggestion"] == stub_planner.reply
    # the Planner was invoked exactly once, with the recorded block_reason:
    # the blocking step id and the cause both reach the prompt
    assert len(stub_planner.prompts) == 1
    prompt = stub_planner.prompts[0]
    assert t2 in prompt
    assert "stuck task" in prompt
    assert "ship the thing" in prompt


def test_blocked_workflow_detail_exposes_planner_suggestion(api_db,
                                                            stub_planner):
    """The workflow detail carries planner_suggestion alongside block_reason."""
    wf, t2 = _strand_one_task(api_db)
    detail = _workflow_detail(api_db, wf)
    assert detail["status"] == "blocked"
    assert detail["block_reason"]["step_id"] == t2
    assert detail["planner_suggestion"] == stub_planner.reply


def test_planner_failure_leaves_blocked_transition_intact(api_db, monkeypatch):
    """A failing Planner call never disturbs the blocked transition."""
    class Boom:
        def chat(self, *a, **kw):
            raise RuntimeError("planner down")

    monkeypatch.setattr(suggest_mod, "resolve_client",
                        lambda s, explicit=None: Boom())
    wf, t2 = _strand_one_task(api_db)
    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "blocked"
    assert json.loads(row["block_reason_json"])["step_id"] == t2
    assert not row["planner_suggestion"]


def test_unconfigured_planner_blocks_without_suggestion(api_db, monkeypatch):
    """No planner client resolvable: the workflow still blocks, suggestion
    stays empty."""
    monkeypatch.setattr(suggest_mod, "resolve_client",
                        lambda s, explicit=None: None)
    wf, _ = _strand_one_task(api_db)
    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "blocked"
    assert not row["planner_suggestion"]


def test_plan_validation_block_gets_suggestion(api_db):
    """The planning-failure block (step 'planning') also gets a suggestion,
    built from its recorded block reason through the planner client the
    planning call already holds."""
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(api_db, "o/r")
    wf = repo_workflows.create_workflow(api_db, pid, "adhoc",
                                        "unplanable goal")

    class ScriptedP:
        def __init__(self, replies):
            self.replies = list(replies)

        def chat(self, message, **kw):
            r = self.replies.pop(0)
            return ChatResponse(run_id="r", session_id="s",
                                final_output=r, usage={})

    # two invalid planning replies -> blocked; the third reply is the
    # suggestion the blocked transition asks the same client for
    p = ScriptedP(["not json", "still not json",
                   "Clarify the goal: the planner cannot decompose it."])
    assert plan_workflow(api_db, p, s, wf, "o/r") == "blocked"
    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "blocked"
    assert row["planner_suggestion"] == \
        "Clarify the goal: the planner cannot decompose it."
    assert json.loads(row["block_reason_json"])["step_id"] == "planning"


def test_replan_clears_stale_suggestion(api_db, stub_planner):
    """A successful replan clears the block reason and the suggestion that
    was advice for that stale block, so neither rides into the next run."""
    wf, _ = _strand_one_task(api_db)
    assert repo_workflows.get_workflow(api_db, wf)["planner_suggestion"]
    # the review path's memory-promotion hook leaves its transaction open on
    # this connection (pre-existing); commit so the replan's BEGIN starts clean
    api_db.commit()
    s = Settings(_env_file=None)
    assert plan_workflow(api_db, ScriptedGood(), s, wf, "o/r") == "running"
    row = repo_workflows.get_workflow(api_db, wf)
    assert row["block_reason_json"] is None
    assert row["planner_suggestion"] is None


class ScriptedGood:
    def chat(self, message, **kw):
        return ChatResponse(run_id="r", session_id="s",
                            final_output=GOOD_PLAN, usage={})


def test_non_blocked_workflow_detail_has_no_planner_suggestion(api_db):
    """A running workflow carries no planner_suggestion in the projection."""
    pid = repo_projects.upsert_project(api_db, "o/r")
    wf = repo_workflows.create_workflow(api_db, pid, "adhoc", "g")
    repo_workflows.set_status(api_db, wf, "running")
    detail = _workflow_detail(api_db, wf)
    assert "planner_suggestion" not in detail


class RecordingGoodPlanner:
    """Replies with a valid plan and records every prompt it was sent."""

    def __init__(self):
        self.prompts = []

    def chat(self, message, **kw):
        self.prompts.append(message)
        return ChatResponse(run_id="r", session_id="s",
                            final_output=GOOD_PLAN, usage={})


def _replan_events(conn, workflow_id):
    return [row["message"] for row in conn.execute(
        "SELECT message FROM events WHERE scope='workflow' AND ref=? "
        "ORDER BY event_id", (workflow_id,)).fetchall()]


def test_replan_command_payload_refreshes_suggestion(api_db, stub_planner):
    """The replan request payload passes planner_suggestion alongside the
    replan message: the command handler stores it on the workflow record and
    the message reaches the workflow timeline."""
    from clams.db import repo_commands
    from clams.planner.commands import drain_commands

    wf, _ = _strand_one_task(api_db)
    api_db.commit()
    repo_commands.insert_command(
        api_db, "replan",
        {"message": "Operator requested a replan: re-read the goal.",
         "planner_suggestion": "Forwarded from the UI: fix t2's gate first."},
        "web-ui", target=wf)
    assert drain_commands(api_db) == 1
    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "planning"
    # the payload's suggestion wins over the one stored at the block
    assert row["planner_suggestion"] == "Forwarded from the UI: fix t2's gate first."
    assert any(m.startswith("replan requested by web-ui: Operator requested")
               for m in _replan_events(api_db, wf))


def test_replan_command_without_suggestion_keeps_stored_one(api_db,
                                                           stub_planner):
    """A replan payload without planner_suggestion leaves the stored
    suggestion untouched — the block transition's advice still rides along."""
    from clams.db import repo_commands
    from clams.planner.commands import drain_commands

    wf, _ = _strand_one_task(api_db)
    stored = repo_workflows.get_workflow(api_db, wf)["planner_suggestion"]
    assert stored
    api_db.commit()
    repo_commands.insert_command(api_db, "replan", {}, "web-ui", target=wf)
    assert drain_commands(api_db) == 1
    row = repo_workflows.get_workflow(api_db, wf)
    assert row["status"] == "planning"
    assert row["planner_suggestion"] == stored


def test_replan_message_to_planner_carries_suggestion(api_db, stub_planner):
    """The replan prompt sent to the Planner carries the recorded suggestion
    alongside the replan context, and a successful replan clears it."""
    wf, _ = _strand_one_task(api_db)
    suggestion = repo_workflows.get_workflow(api_db, wf)["planner_suggestion"]
    assert suggestion
    # the review path's memory-promotion hook leaves its transaction open on
    # this connection (pre-existing); commit so the replan's BEGIN starts clean
    api_db.commit()
    s = Settings(_env_file=None)
    planner = RecordingGoodPlanner()
    assert plan_workflow(api_db, planner, s, wf, "o/r") == "running"
    assert len(planner.prompts) == 1
    prompt = planner.prompts[0]
    assert "## Planner suggestion from the block" in prompt
    assert suggestion in prompt
    # consumed by the replan: cleared with the stale block reason
    row = repo_workflows.get_workflow(api_db, wf)
    assert row["planner_suggestion"] is None
    assert row["block_reason_json"] is None


def test_planning_block_replan_carries_suggestion_without_prior_tasks(api_db):
    """A workflow that blocked during planning (no tasks, so no replan
    context) still hands its suggestion to the Planner on the replan."""
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(api_db, "o/r")
    wf = repo_workflows.create_workflow(api_db, pid, "adhoc",
                                        "unplanable goal")

    class ScriptedP:
        def __init__(self, replies):
            self.replies = list(replies)
            self.prompts = []

        def chat(self, message, **kw):
            self.prompts.append(message)
            r = self.replies.pop(0)
            return ChatResponse(run_id="r", session_id="s",
                                final_output=r, usage={})

    blocked = ScriptedP(["not json", "still not json",
                         "Rewrite the goal as a decomposable objective."])
    assert plan_workflow(api_db, blocked, s, wf, "o/r") == "blocked"
    api_db.commit()
    planner = RecordingGoodPlanner()
    assert plan_workflow(api_db, planner, s, wf, "o/r") == "running"
    prompt = planner.prompts[0]
    assert "## Planner suggestion from the block" in prompt
    assert "Rewrite the goal as a decomposable objective." in prompt
