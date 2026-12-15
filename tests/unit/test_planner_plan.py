"""WP4: planning via fake Claudio-P — valid, repair, blocked."""
from __future__ import annotations

import json

from clams.config import Settings
from clams.claudio_client import ChatResponse, ClaudioError, ClaudioUnavailable
from clams.db import repo_projects, repo_tasks, repo_workflows, repo_alerts
from clams.planner.plan import plan_workflow, extract_json


class ScriptedP:
    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    def chat(self, message, **kw):
        self.prompts.append(message)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return ChatResponse(run_id="r", session_id="s", final_output=r,
                            usage={})


def _wf(db):
    pid = repo_projects.upsert_project(db, "o/r")
    return repo_workflows.create_workflow(db, pid, "github", "build a thing", 1)


GOOD = json.dumps({"tasks": [
    {"title": "add module", "objective": "create mod.py",
     "acceptance": "mod.py exists", "run": ["test -f mod.py && echo ok"],
     "writable": ["*.py"], "forbidden": [], "depends_on": []},
    {"title": "add test", "objective": "test it", "acceptance": "tests pass",
     "run": ["pytest -q"], "writable": ["tests/**"], "forbidden": [],
     "depends_on": [1]},
]})


def test_extract_json_with_prose():
    assert extract_json('Here you go:\n{"tasks": []}\nEnjoy!') == {"tasks": []}


def test_extract_json_repairs_missing_closing_brace():
    # A reply complete except for the final brace (model dropped it, or an
    # output-token cap clipped it) parses once the open objects are closed.
    assert extract_json('prose {"understanding": [], "conflicts": []') == \
        {"understanding": [], "conflicts": []}


def test_extract_json_rejects_truncated_values():
    try:
        extract_json('{"tasks": [')
    except ValueError:
        pass
    else:
        raise AssertionError("truncated array must not parse")


def test_plan_creates_tasks(db):
    wf = _wf(db)
    s = Settings(_env_file=None)
    status = plan_workflow(db, ScriptedP([GOOD]), s, wf, "o/r")
    assert status == "running"
    tasks = repo_tasks.list_tasks(db, wf)
    assert [t["sequence_index"] for t in tasks] == [1, 2]
    assert tasks[1]["depends_on"] == "[1]"
    assert repo_workflows.get_workflow(db, wf)["status"] == "running"
    assert repo_workflows.get_workflow(db, wf)["plan_json"]


def test_plan_enforces_five_task_limit_even_with_legacy_setting(db):
    wf = _wf(db)
    tasks = [{
        "title": f"task {i}", "objective": f"do {i}",
        "acceptance": f"check {i}", "run": ["echo ok"],
        "writable": ["*.py"], "forbidden": [], "depends_on": [],
    } for i in range(1, 7)]
    six_tasks = json.dumps({"tasks": tasks})
    p = ScriptedP([six_tasks, six_tasks])

    status = plan_workflow(db, p, Settings(_env_file=None, max_plan_tasks=7),
                           wf, "o/r")

    assert status == "blocked"
    assert "1 through 5 tasks" in p.prompts[0]
    assert "never more than five" in p.prompts[0]


def test_plan_repair_retry_succeeds(db):
    wf = _wf(db)
    s = Settings(_env_file=None)
    p = ScriptedP(["not json at all", GOOD])
    status = plan_workflow(db, p, s, wf, "o/r")
    assert status == "running"
    assert "invalid" in p.prompts[1].lower() or "corrected" in p.prompts[1].lower()


def test_plan_blocked_after_two_bad(db):
    wf = _wf(db)
    s = Settings(_env_file=None)
    status = plan_workflow(db, ScriptedP(["garbage", "still garbage"]), s,
                           wf, "o/r")
    assert status == "blocked"
    assert repo_alerts.open_count(db) == 1


def test_plan_blocked_records_failure_reason(db):
    """A workflow parked in 'blocked' carries the validation error as its
    structured failure reason (claudio#278/#283/#284): the UI detail page
    must be able to explain the empty task list instead of showing nothing.
    Uses a structural defect (duplicate titles) — a vacuous check no longer
    blocks on the spot (#325)."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    bad = json.dumps({"tasks": [
        {"title": "dup", "objective": "o", "acceptance": "a",
         "run": ["pytest -q"], "writable": ["docs/**"], "forbidden": [],
         "depends_on": []},
        {"title": "dup", "objective": "o2", "acceptance": "a",
         "run": ["pytest -q"], "writable": ["docs/**"], "forbidden": [],
         "depends_on": []}]})
    assert plan_workflow(db, ScriptedP([bad, bad]), s, wf, "o/r") == "blocked"
    row = repo_workflows.get_workflow(db, wf)
    reason = json.loads(row["failure_reason_json"])
    assert reason["code"] == "plan_validation_failed"
    assert reason["issue_ref"] == "#1"
    assert "unique" in reason["detail"]


# ------------------------------------- vacuous checks: repair, don't block (#325)

VACUOUS = json.dumps({"tasks": [{
    "title": "add guidance", "objective": "document it",
    "acceptance": "text present",
    "run": ["grep -rqF 'Prefer targeted edits' docs/"],
    "writable": ["docs/**"], "forbidden": [], "depends_on": []}]})


def test_plan_vacuous_check_repaired_not_blocked(db):
    """A vacuous check is the planner's mistake: the repair prompt gets it
    fixed and the workflow runs — it must not block (#325)."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    p = ScriptedP([VACUOUS, VACUOUS, GOOD])
    assert plan_workflow(db, p, s, wf, "o/r") == "running"
    assert len(p.prompts) == 3  # initial + two vacuous repairs
    assert "without proving" in p.prompts[1]


def test_plan_vacuous_check_defers_instead_of_blocking(db):
    """A planner that cannot fix the vacuous check keeps the workflow
    retryable in 'planning' (replan-bounded), never parked in 'blocked'
    on the spot (#325)."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    p = ScriptedP([VACUOUS, VACUOUS, VACUOUS])
    assert plan_workflow(db, p, s, wf, "o/r") == "planning"
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "planning"
    assert row["replans"] == 1            # bounded by the replan budget
    assert row["plan_json"] is None       # still no plan, but retryable
    assert repo_alerts.open_count(db) == 1


def test_plan_vacuous_blocks_only_when_replan_budget_spent(db):
    """The deferral is bounded: a planner that keeps proposing vacuous
    checks across the whole replan budget still escalates to 'blocked'
    instead of hot-looping forever (#325)."""
    wf = _wf(db)
    s = Settings(_env_file=None, max_replans=1)
    assert plan_workflow(db, ScriptedP([VACUOUS] * 3), s,
                         wf, "o/r") == "planning"
    assert plan_workflow(db, ScriptedP([VACUOUS] * 3), s,
                         wf, "o/r") == "blocked"
    row = repo_workflows.get_workflow(db, wf)
    reason = json.loads(row["failure_reason_json"])
    assert reason["code"] == "plan_validation_failed"
    assert "vacuous" in reason["detail"] or "grep" in reason["detail"]


def test_plan_success_clears_stale_block_reason(db):
    """After an operator replan lifts a blocked workflow and planning
    succeeds, the stale block reason must not keep being served."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    assert plan_workflow(db, ScriptedP(["garbage", "garbage"]), s,
                         wf, "o/r") == "blocked"
    assert repo_workflows.get_workflow(db, wf)["failure_reason_json"]
    assert plan_workflow(db, ScriptedP([GOOD]), s, wf, "o/r") == "running"
    assert repo_workflows.get_workflow(db, wf)["failure_reason_json"] is None


# ------------------------------------------- transient infra must not wedge (§13)
# Regression for workflow 5dba1d8b (claudio#136): a momentary claudio-planner
# outage parked a zero-task, no-plan workflow in 'blocked' — a dead end the
# planner loop never revisits — so it failed without ever having a plan.

def test_plan_unreachable_stays_planning(db):
    """An unreachable endpoint is infra, not an unplanable goal: the workflow
    must stay retryable (planning), not jump to the blocked dead end."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    err = ClaudioUnavailable("claudio chat unreachable: [Errno 111] "
                             "Connection refused")
    status = plan_workflow(db, ScriptedP([err, err]), s, wf, "o/r")
    assert status == "planning"
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "planning"
    assert row["replans"] == 1            # bounded by the replan budget
    assert row["plan_json"] is None       # still no plan, but retryable
    assert repo_alerts.open_count(db) == 1


def test_plan_unreachable_blocks_when_budget_exhausted(db):
    """A sustained outage still escalates: once the replan budget is spent the
    workflow blocks with an error alert instead of hot-looping forever."""
    wf = _wf(db)
    s = Settings(_env_file=None, max_replans=1)
    err = ClaudioUnavailable("claudio chat unreachable: refused")
    assert plan_workflow(db, ScriptedP([err, err]), s, wf, "o/r") == "planning"
    assert plan_workflow(db, ScriptedP([err, err]), s, wf, "o/r") == "blocked"
    assert repo_workflows.get_workflow(db, wf)["replans"] == 1


def test_plan_success_clears_deferral_alert(db):
    """The deferral alert is self-resolving: the cycle that finally plans
    clears the open 'plan' probe."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    err = ClaudioUnavailable("claudio chat unreachable: refused")
    assert plan_workflow(db, ScriptedP([err, err]), s, wf, "o/r") == "planning"
    assert repo_alerts.open_count(db) == 1
    assert plan_workflow(db, ScriptedP([GOOD]), s, wf, "o/r") == "running"
    assert repo_alerts.open_count(db) == 0


# ------------------------------------- stopped planner agent: defer, don't block (#334)

def test_plan_agent_stopped_defers_like_infra(db):
    """#334: a stopped planner agent (409 agent_not_running) is an
    operator-startable infra state, not an unplanable goal: the workflow
    defers in 'planning' (replan-bounded) instead of blocking with a
    misleading plan_validation_failed — once the agent is started, the next
    cycle plans it with no operator replan."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    err = ClaudioError('claudio chat failed 409: {"error":{"code":'
                       '"agent_not_running","message":"Agent runtime is '
                       'stopped.","retryable":false}}', status=409)
    status = plan_workflow(db, ScriptedP([err, err]), s, wf, "o/r")
    assert status == "planning"
    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "planning"
    assert row["replans"] == 1             # bounded by the replan budget
    assert row["failure_reason_json"] is None
    assert repo_alerts.open_count(db) == 1


def test_plan_agent_stopped_recovers_when_agent_starts(db):
    """The deferral pays off: the cycle after the operator starts the agent
    plans the workflow and clears the alert."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    err = ClaudioError('claudio chat failed 409: {"error":{"code":'
                       '"agent_not_running"}}', status=409)
    assert plan_workflow(db, ScriptedP([err, err]), s, wf, "o/r") == "planning"
    assert plan_workflow(db, ScriptedP([GOOD]), s, wf, "o/r") == "running"
    assert repo_alerts.open_count(db) == 0


def test_plan_other_409_is_not_deferred(db):
    """Only agent_not_running is the stopped-runtime class; another 409 is a
    real planning failure and still blocks (#334)."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    err = ClaudioError('claudio chat failed 409: {"error":{"code":'
                       '"agent_already_running"}}', status=409)
    assert plan_workflow(db, ScriptedP([err, err]), s, wf, "o/r") == "blocked"


def test_plan_rejects_cyclic(db):
    wf = _wf(db)
    s = Settings(_env_file=None)
    cyclic = json.dumps({"tasks": [
        {"title": "a", "objective": "o", "acceptance": "a", "run": ["x"],
         "writable": ["*"], "depends_on": [2]},
        {"title": "b", "objective": "o", "acceptance": "a", "run": ["x"],
         "writable": ["*"], "depends_on": [1]},
    ]})
    status = plan_workflow(db, ScriptedP([cyclic, cyclic]), s, wf, "o/r")
    assert status == "blocked"


def test_replan_replaces_tasks_without_collision(db):
    """Regression: replanning a workflow that already has tasks used to hit
    UNIQUE(workflow_id, sequence_index)/(title) and stick in 'planning'."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    assert plan_workflow(db, ScriptedP([GOOD]), s, wf, "o/r") == "running"
    # fail task 1 so the replan context has something to report
    t1 = repo_tasks.list_tasks(db, wf)[0]
    repo_tasks.transition(db, t1["task_id"], "ready")
    repo_tasks.transition(db, t1["task_id"], "dispatched")
    repo_tasks.transition(db, t1["task_id"], "running")
    db.execute("UPDATE tasks SET error_log='gate fail: no tests' WHERE task_id=?",
               (t1["task_id"],))
    repo_workflows.set_status(db, wf, "planning")   # what review does on replan
    # same plan back (identical titles -> the collision case)
    assert plan_workflow(db, ScriptedP([GOOD]), s, wf, "o/r") == "running"
    tasks = repo_tasks.list_tasks(db, wf)
    assert [t["sequence_index"] for t in tasks] == [1, 2]
    assert repo_workflows.get_workflow(db, wf)["status"] == "running"
    msgs = [r["message"] for r in db.execute(
        "SELECT message FROM events WHERE scope='workflow'").fetchall()]
    # reconcile logs the swap summary itself (84d470e): identical titles are
    # reused in place, nothing is deleted
    assert any("reused 2" in m for m in msgs)


def test_replan_prompt_includes_prior_results(db):
    wf = _wf(db)
    s = Settings(_env_file=None)
    plan_workflow(db, ScriptedP([GOOD]), s, wf, "o/r")
    t1 = repo_tasks.list_tasks(db, wf)[0]
    db.execute("UPDATE tasks SET status='failed', error_log='boom' "
               "WHERE task_id=?", (t1["task_id"],))
    repo_workflows.set_status(db, wf, "planning")
    p = ScriptedP([GOOD])
    plan_workflow(db, p, s, wf, "o/r")
    assert "This is a replan" in p.prompts[0]
    assert "add module" in p.prompts[0]      # prior title carried
    assert "boom" in p.prompts[0]            # prior failure detail carried


def test_replan_revives_reused_failed_tasks(db):
    """claudio-vscode #1 regression: an LLM replan that re-proposes the same
    titles reused the failed rows in place but never re-queued them, so the
    budget burned in ~90 s ('reused 4, created 0') with zero execution."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    plan_workflow(db, ScriptedP([GOOD]), s, wf, "o/r")
    t1 = repo_tasks.list_tasks(db, wf)[0]
    db.execute("UPDATE tasks SET status='failed', attempt=1, "
               "error_log='boom' WHERE task_id=?", (t1["task_id"],))
    repo_workflows.set_status(db, wf, "planning")
    assert plan_workflow(db, ScriptedP([GOOD]), s, wf, "o/r") == "running"
    row = repo_tasks.get_task(db, t1["task_id"])
    assert row["status"] == "pending"
    assert row["attempt"] == 0


def test_replan_blocked_keeps_old_tasks(db):
    """An invalid replan must not destroy the existing task set."""
    wf = _wf(db)
    s = Settings(_env_file=None)
    plan_workflow(db, ScriptedP([GOOD]), s, wf, "o/r")
    repo_workflows.set_status(db, wf, "planning")
    assert plan_workflow(db, ScriptedP(["nope", "still nope"]), s,
                         wf, "o/r") == "blocked"
    assert len(repo_tasks.list_tasks(db, wf)) == 2


def test_github_tasks_get_no_parent_issue_number(db):
    """Regression: tasks must not inherit the workflow's gh_issue_number —
    that silently disabled sub-issue creation (project_tasks_created skips
    tasks that already carry a number)."""
    from clams.github import projection
    from clams.db import repo_outbox
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "goal", 42)
    s = Settings(_env_file=None)
    plan_workflow(db, ScriptedP([GOOD]), s, wf, "o/r")
    for t in repo_tasks.list_tasks(db, wf):
        assert t["gh_issue_number"] is None
    n = projection.project_tasks_created(db, wf, "o/r")
    assert n == 2
    kinds = [r["kind"] for r in db.execute(
        "SELECT kind FROM outbox WHERE kind='gh_subissue'").fetchall()]
    assert kinds == ["gh_subissue", "gh_subissue"]


# ---------------------------------------------------------------------------
# #558 — umbrella grouping codified on the shared code path
# ---------------------------------------------------------------------------

UMBRELLA_GOAL = """Umbrella: engine transient-failure resilience

## Grouped issues

- [ ] #355
- [ ] #360

## Why these belong together

- #355 — a single oversized stdout line aborts the request in
  engine/process.py line handling.
- #360 — EHOSTUNREACH surfaces as a terminal error in the
  runs/manager.py retryability table.
"""


def test_umbrella_code_path_trace_groups_by_path():
    from clams.planner.plan import umbrella_code_path_trace
    groups = umbrella_code_path_trace(UMBRELLA_GOAL)
    # distinct code paths stay distinct groups — never merged on symptom
    # similarity alone
    assert len(groups) == 2
    paths = {g["code_path"] for g in groups}
    assert paths == {"engine/process.py", "runs/manager.py"}
    # same path twice -> one group with both members
    same = UMBRELLA_GOAL.replace("runs/manager.py retryability table",
                                 "engine/process.py retryability table")
    groups = umbrella_code_path_trace(same)
    assert len(groups) == 1
    assert groups[0]["code_path"] == "engine/process.py"
    assert len(groups[0]["members"]) == 2


def test_umbrella_trace_empty_for_plain_goal():
    from clams.planner.plan import umbrella_code_path_trace
    assert umbrella_code_path_trace("build a thing") == []
    assert umbrella_code_path_trace("") == []


def test_plan_workflow_includes_grouping_trace(db):
    """The deterministic trace rides into the planning prompt, so the
    grouping heuristic is live in the runtime step, not dead code."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", UMBRELLA_GOAL, 7)
    p = ScriptedP([GOOD])
    assert plan_workflow(db, p, Settings(_env_file=None), wf, "o/r") == \
        "running"
    assert "Deterministic code-path trace" in p.prompts[0]
    assert "engine/process.py" in p.prompts[0]


def test_plan_prompt_states_code_path_grouping():
    """#558 asked for the heuristic to be explicit in the grouping step."""
    from clams import prompts
    text = prompts.PROMPTS["plan"].default
    assert "code path" in text and "symptom" in text
