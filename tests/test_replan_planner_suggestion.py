"""#403 regression: the replan flow forwards the Planner's suggestion.

When a workflow blocks, the Planner reviews the block and leaves a 'how to
move forward' suggestion on the record (``planner.suggestion``). An operator
replan must hand that advice back to the Planner with the replan request —
through the command drain (``planner.commands``, which also refreshes the
stored column from the command payload) and into the replanning prompt
(``planner.plan._planner_context``) — so the regenerated plan is built from
the advice the Planner already gave, and a future refactor cannot silently
drop it.

These tests drive the whole flow end to end: a real blocked transition whose
Planner emits a distinctive suggestion, a replan command drained through the
command handler, and a replanner that *parses the suggestion back out of the
prompt it is sent* and embeds it in the plan it returns. The suggestion text
must therefore appear in the replanner's input prompt and in the plan stored
on the workflow (and in its regenerated task rows) — if any hop between the
block and the regenerated plan drops it, the round-trip breaks and the test
fails. The suggestion is consumed exactly once: a successful replan clears it.
"""
from __future__ import annotations

import json

import pytest

from clams.claudio_client import ChatResponse
from clams.config import Settings
from clams.db import (repo_commands, repo_projects, repo_tasks,
                      repo_workflows)
from clams.planner import review as review_mod
from clams.planner import suggestion as suggest_mod
from clams.planner.commands import drain_commands
from clams.planner.plan import plan_workflow

#: The section header plan._planner_context appends when the workflow carries
#: a suggestion; mirrors the literal in src/clams/planner/plan.py.
SUGGESTION_HEADER = "## Planner suggestion from the block"

BLOCK_SUGGESTION = ("SUGGEST-7F3A: split t2's gate into two checks, then "
                    "retry t2 with the tightened run command.")
PAYLOAD_SUGGESTION = ("SUGGEST-9B21: re-scope the goal to one module, drop "
                      "the t1/t2 split, and replan from scratch.")


def extract_forwarded_suggestion(prompt: str):
    """The suggestion text out of a replan prompt, exactly as the Planner sees
    it. Returns None when the prompt carries no suggestion section."""
    idx = prompt.find(SUGGESTION_HEADER)
    if idx < 0:
        return None
    rest = prompt[idx + len(SUGGESTION_HEADER):]
    end = rest.find("\n\n## ")
    return (rest if end < 0 else rest[:end]).strip()


class BlockSuggestionPlanner:
    """The Planner at the blocked transition: replies with a fixed suggestion."""

    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    def chat(self, message, **kw):
        self.prompts.append(message)
        return ChatResponse(run_id="r", session_id="s",
                            final_output=self.reply, usage={})


class SuggestionDrivenPlanner:
    """The replanner. Reads the suggestion back out of the prompt it is sent
    and makes it the regenerated task's objective, so the plan output is only
    correct if the suggestion actually reached the replanner's input."""

    def __init__(self):
        self.prompts = []
        self.parsed_suggestion = None

    def chat(self, message, **kw):
        self.prompts.append(message)
        self.parsed_suggestion = extract_forwarded_suggestion(message)
        plan = {"tasks": [{
            "title": "regenerated from the planner suggestion",
            "objective": self.parsed_suggestion
                         or "NO SUGGESTION WAS FORWARDED TO THE REPLANNER",
            "acceptance": "the regenerated plan carries the forwarded "
                          "planner suggestion",
            "run": ["test -f mod.py && echo ok"],
            "writable": ["*.py"],
            "forbidden": [],
            "depends_on": [],
        }]}
        return ChatResponse(run_id="r", session_id="s",
                            final_output=json.dumps(plan), usage={})


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "replan_suggestion.db")
    from clams.db import connect, migrate
    conn = connect(path)
    migrate(conn)
    yield conn
    conn.close()


def _block_a_workflow(db, settings):
    """Drive a real blocked transition: t1 succeeds, t2 strands, review
    blocks the workflow. Returns the workflow id."""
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
    review_mod.review_workflow(db, wf, settings)
    # the review path's memory-promotion hook leaves its transaction open on
    # this connection (pre-existing); commit so the next BEGIN starts clean
    db.commit()
    return wf


def _assert_suggestion_in_regenerated_plan(db, wf, suggestion, replanner):
    """Shared end-of-flow checks: the suggestion reached the replanner's input
    and is reflected in the regenerated plan and its task rows."""
    assert replanner.parsed_suggestion == suggestion, (
        "the suggestion did not survive the round trip through the replan "
        "prompt")
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "running"
    plan = json.loads(row["plan_json"])
    assert suggestion in [t["objective"] for t in plan["tasks"]], (
        "the regenerated plan does not carry the forwarded suggestion")
    tasks = repo_tasks.list_tasks(db, wf)
    regenerated = [t for t in tasks
                   if t["title"] == "regenerated from the planner suggestion"]
    assert len(regenerated) == 1
    assert regenerated[0]["objective"] == suggestion
    # consumed exactly once: a successful replan clears the advice
    assert row["planner_suggestion"] is None


def test_replan_forwards_the_stored_block_suggestion_into_the_plan(db,
                                                                  monkeypatch):
    """The suggestion the Planner emitted at the block rides along with the
    replan request and reaches the replanner's prompt and the regenerated
    plan."""
    settings = Settings(_env_file=None)
    block_planner = BlockSuggestionPlanner(BLOCK_SUGGESTION)
    monkeypatch.setattr(suggest_mod, "resolve_client",
                        lambda s, explicit=None: explicit or block_planner)

    wf = _block_a_workflow(db, settings)
    assert repo_workflows.get_workflow(db, wf)["status"] == "blocked"
    assert repo_workflows.get_workflow(db, wf)["planner_suggestion"] == \
        BLOCK_SUGGESTION

    # operator replan through the command drain; the payload carries no
    # suggestion, so the one stored at the block must ride along untouched
    repo_commands.insert_command(db, "replan",
                                 {"message": "re-plan using the recorded "
                                             "advice"},
                                 "web-ui", target=wf)
    assert drain_commands(db) == 1
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "planning"
    assert row["planner_suggestion"] == BLOCK_SUGGESTION

    replanner = SuggestionDrivenPlanner()
    assert plan_workflow(db, replanner, settings, wf, "o/r") == "running"
    assert len(replanner.prompts) == 1
    assert BLOCK_SUGGESTION in replanner.prompts[0]
    _assert_suggestion_in_regenerated_plan(db, wf, BLOCK_SUGGESTION,
                                           replanner)


def test_replan_payload_suggestion_reaches_the_regenerated_plan(db,
                                                               monkeypatch):
    """A suggestion handed to the replan *request* (command payload) is what
    the replanner receives and what the regenerated plan is built from — the
    payload hop cannot be dropped either."""
    settings = Settings(_env_file=None)
    # no planner client at the block: nothing is stored on the transition, so
    # the only way the suggestion can reach the replanner is the payload
    monkeypatch.setattr(suggest_mod, "resolve_client",
                        lambda s, explicit=None: None)

    wf = _block_a_workflow(db, settings)
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "blocked"
    assert not row["planner_suggestion"]

    repo_commands.insert_command(
        db, "replan",
        {"message": "operator replan with fresh advice",
         "planner_suggestion": PAYLOAD_SUGGESTION},
        "web-ui", target=wf)
    assert drain_commands(db) == 1
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "planning"
    assert row["planner_suggestion"] == PAYLOAD_SUGGESTION

    replanner = SuggestionDrivenPlanner()
    assert plan_workflow(db, replanner, settings, wf, "o/r") == "running"
    assert len(replanner.prompts) == 1
    assert PAYLOAD_SUGGESTION in replanner.prompts[0]
    _assert_suggestion_in_regenerated_plan(db, wf, PAYLOAD_SUGGESTION,
                                           replanner)
