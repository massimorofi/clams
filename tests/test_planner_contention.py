"""Planner contention scheduling (clams.planner.contention).

Before a plan's tasks are scheduled, each task's target-file set is compared
against ``repo_contention.in_flight_file_sets()``. These tests pin the three
contract cases:

(a) a task whose target files overlap an in-flight workflow's recorded files
    is flagged with a warning and ordered after that workflow's holder
    instead of running concurrently;
(b) a task targeting a high-contention path (``src/clams/db/repo_tasks.py``,
    ``package.json``, ``src/clams/executor/runner.py``) is serialized against
    an in-flight workflow that touched it — including when the two sides name
    different files of the same shared family;
(c) a task with no overlap is scheduled unchanged, with no warning.

The store side is exercised through the real migrated DB (the shared ``db``
fixture), and the planner side through ``plan_workflow`` with a scripted
Claudio-P, so the wiring — not just the pure function — is covered.
"""
from __future__ import annotations

import json

from clams.claudio_client import ChatResponse
from clams.config import Settings
from clams.contracts import Plan, validate_plan
from clams.db import (repo_contention, repo_projects, repo_tasks,
                      repo_workflows)
from clams.planner import contention
from clams.planner.plan import plan_workflow


# --------------------------------------------------------------------- helpers

def _workflow(conn, workflow_id: str, status: str = "running") -> str:
    project_id = repo_projects.upsert_project(conn, f"clams/{workflow_id}")
    repo_workflows.create_workflow(conn, project_id, "adhoc",
                                   f"goal for {workflow_id}",
                                   workflow_id=workflow_id)
    repo_workflows.set_status(conn, workflow_id, status)
    return workflow_id


def _task(title: str, writable: list[str],
          depends_on: list[int] | None = None) -> dict:
    """A PlanTask-shaped dict (validates under contracts.Plan)."""
    return {"title": title, "objective": f"do {title}",
            "acceptance": f"{title} done", "run": ["pytest -q tests/x.py"],
            "writable": writable, "forbidden": [],
            "depends_on": depends_on or []}


def _entry(sched, **kw):
    """First schedule entry matching all key/value pairs in kw."""
    for i, e in enumerate(sched.entries):
        if all(e.get(k) == v for k, v in kw.items()):
            return i, e
    raise AssertionError(f"no entry matching {kw} in {sched.entries}")


class ScriptedP:
    def __init__(self, replies):
        self.replies = list(replies)

    def chat(self, message, **kw):
        r = self.replies.pop(0)
        return ChatResponse(run_id="r", session_id="s", final_output=r,
                            usage={})


# ------------------------------------------------- high-contention path table

def test_high_contention_paths_are_the_declared_families():
    assert contention.HIGH_CONTENTION_PATHS == (
        "package.json",
        "src/clams/db/repo_*.py",
        "src/clams/executor/runner.py",
    )


def test_is_high_contention_membership():
    for p in ("package.json",
              "src/clams/db/repo_tasks.py",
              "src/clams/db/repo_contention.py",
              "src/clams/executor/runner.py"):
        assert contention.is_high_contention(p), p
    for p in ("src/clams/db/conn.py",
              "src/clams/executor/loop.py",
              "frontend/package.json",
              "docs/guide.md"):
        assert not contention.is_high_contention(p), p


def test_overlap_reason_direct_and_family():
    # direct overlap
    assert contention.overlap_reason("a.py", "a.py") == contention.REASON_EXACT
    assert contention.overlap_reason("src/clams/db/",
                                     "src/clams/db/repo_tasks.py") \
        == contention.REASON_PREFIX
    assert contention.overlap_reason("src/clams/db/*.py",
                                     "src/clams/db/repo_tasks.py") \
        == contention.REASON_GLOB
    # high-contention family: different files, same shared module pattern
    assert contention.overlap_reason(
        "src/clams/db/repo_tasks.py",
        "src/clams/db/repo_contention.py") \
        == "high-contention path (src/clams/db/repo_*.py)"
    # no overlap: conn.py is not in the repo_* family
    assert contention.overlap_reason("src/clams/db/conn.py",
                                     "src/clams/db/repo_tasks.py") is None
    assert contention.overlap_reason("docs/a.md", "docs/b.md") is None


# ------------------------------------------------- (a) overlap: warn + order

def test_overlapping_task_warns_and_is_ordered_after_holder():
    in_flight = {"wf-holder": {"src/clams/planner/plan.py"}}
    tasks = [_task("edit planner", ["src/clams/planner/plan.py"]),
             _task("write docs", ["docs/guide.md"])]

    sched = contention.schedule(tasks, in_flight)

    # (a) flagged with a warning naming the task, the holder and the file
    assert len(sched.warnings) == 1
    w = sched.warnings[0]
    assert "edit planner" in w and "wf-holder" in w
    assert "src/clams/planner/plan.py" in w

    # ordered after the in-flight holder ...
    h_idx, h_entry = _entry(sched, kind="in_flight",
                            workflow_id="wf-holder")
    c_idx, c_entry = _entry(sched, kind="task", title="edit planner")
    assert h_entry["wave"] == 0
    assert c_idx > h_idx
    assert c_entry["serialized_after"] == ["wf-holder"]
    # ... and NOT concurrently with it: the holder runs in wave 0, the
    # contending task is pushed to a later wave
    assert c_entry["wave"] > h_entry["wave"]
    # the non-overlapping sibling stays concurrent (wave 0)
    _, d_entry = _entry(sched, kind="task", title="write docs")
    assert d_entry["wave"] == 0
    assert d_entry["serialized_after"] == []

    # the scheduled task list moves the contender behind the wave-0 work
    assert [t["title"] for t in sched.tasks] == ["write docs",
                                                 "edit planner"]
    # and serializes it in the DAG: it now depends on the task ordered
    # before it (chain edge), so it cannot be promoted concurrently
    assert sched.tasks[1]["depends_on"] == [1]


def test_overlap_against_store_in_flight_sets(db):
    """The same behavior driven by the real contention store."""
    holder = _workflow(db, "wf-holder")
    repo_contention.record_touches(db, holder, ["src/clams/planner/plan.py"])
    tasks = [_task("edit planner", ["src/clams/planner/plan.py"]),
             _task("write docs", ["docs/guide.md"])]

    sched = contention.plan_schedule(db, tasks, exclude_workflow="wf-self")

    assert len(sched.warnings) == 1
    assert "wf-holder" in sched.warnings[0]
    assert [t["title"] for t in sched.tasks] == ["write docs",
                                                 "edit planner"]
    _, c_entry = _entry(sched, kind="task", title="edit planner")
    assert c_entry["wave"] == 1


def test_own_workflow_touches_are_not_contention(db):
    """A workflow never contends with itself (replan case)."""
    self_wf = _workflow(db, "wf-self")
    repo_contention.record_touches(db, self_wf, ["src/a.py"])
    tasks = [_task("edit a", ["src/a.py"])]

    sched = contention.plan_schedule(db, tasks, exclude_workflow=self_wf)

    assert sched.warnings == []
    assert sched.tasks == tasks


def test_terminal_holder_is_not_in_flight(db):
    """A done workflow's recorded files no longer serialize anything."""
    holder = _workflow(db, "wf-done", status="done")
    repo_contention.record_touches(db, holder, ["src/a.py"])
    tasks = [_task("edit a", ["src/a.py"])]

    sched = contention.plan_schedule(db, tasks)

    assert sched.warnings == []
    assert sched.tasks == tasks


# ------------------------------------- (b) high-contention path triggers

def test_repo_module_serializes_against_family_holder():
    """repo_tasks.py vs a holder that touched repo_contention.py: different
    files, same shared family — serialized on the module path alone."""
    in_flight = {"wf-db": {"src/clams/db/repo_contention.py"}}
    tasks = [_task("add repo fn", ["src/clams/db/repo_tasks.py"])]

    sched = contention.schedule(tasks, in_flight)

    assert len(sched.warnings) == 1
    assert "high-contention" in sched.warnings[0]
    assert "src/clams/db/repo_*.py" in sched.warnings[0]
    _, entry = _entry(sched, kind="task", title="add repo fn")
    assert entry["serialized_after"] == ["wf-db"]
    assert entry["wave"] == 1


def test_package_json_serializes_against_holder():
    in_flight = {"wf-fe": {"package.json", "frontend/src/App.jsx"}}
    tasks = [_task("add dep", ["package.json"]),
             _task("add doc", ["docs/dep.md"])]

    sched = contention.schedule(tasks, in_flight)

    assert len(sched.warnings) == 1
    assert "add dep" in sched.warnings[0] and "wf-fe" in sched.warnings[0]
    _, dep_entry = _entry(sched, kind="task", title="add dep")
    assert dep_entry["wave"] == 1
    _, doc_entry = _entry(sched, kind="task", title="add doc")
    assert doc_entry["wave"] == 0


def test_executor_runner_serializes_against_holder():
    in_flight = {"wf-run": {"src/clams/executor/runner.py"}}
    tasks = [_task("runner tweak", ["src/clams/executor/runner.py"])]

    sched = contention.schedule(tasks, in_flight)

    assert len(sched.warnings) == 1
    _, entry = _entry(sched, kind="task", title="runner tweak")
    assert entry["serialized_after"] == ["wf-run"]


# ------------------------------------------- (c) no overlap: unchanged

def test_no_overlap_scheduled_unchanged():
    in_flight = {"wf-holder": {"src/clams/planner/plan.py"}}
    tasks = [_task("add api", ["src/clams/api/x.py"]),
             _task("add test", ["tests/test_x.py"], depends_on=[1])]

    sched = contention.schedule(tasks, in_flight)

    assert sched.warnings == []
    # scheduled unchanged: same order, same dicts
    assert sched.tasks == tasks
    # no holder barriers, everything stays concurrent (wave 0)
    assert [e["kind"] for e in sched.entries] == ["task", "task"]
    assert [e["wave"] for e in sched.entries] == [0, 0]
    assert [e["serialized_after"] for e in sched.entries] == [[], []]


def test_empty_in_flight_is_identity():
    tasks = [_task("only", ["src/a.py"])]
    sched = contention.schedule(tasks, {})
    assert sched == contention.ScheduleResult(
        entries=[{"kind": "task", "title": "only", "wave": 0,
                  "serialized_after": [], "warning": None,
                  "task": dict(tasks[0])}],
        tasks=[dict(tasks[0])], warnings=[])


# ------------------------------------------------- DAG integrity under moves

def test_dependent_closure_moves_and_remaps_dag_stays_valid():
    """B depends on contending A: both move, edges remap, and the reordered
    plan still satisfies validate_plan (depends_on references earlier only)."""
    in_flight = {"wf-h": {"x.py"}}
    tasks = [_task("A", ["x.py"]),
             _task("B", ["b.md"], depends_on=[1]),
             _task("C", ["c.md"])]

    sched = contention.schedule(tasks, in_flight)

    assert [t["title"] for t in sched.tasks] == ["C", "A", "B"]
    a, b = sched.tasks[1], sched.tasks[2]
    assert a["depends_on"] == [1]   # chained after C
    assert b["depends_on"] == [2]   # remapped: A moved from 1 to 2
    # the reordered plan is still a valid plan DAG
    validate_plan(Plan.model_validate({"tasks": sched.tasks}))


# --------------------------------------------- planner integration (plan_workflow)

PLAN_JSON = json.dumps({"tasks": [
    {"title": "edit planner", "objective": "touch plan.py",
     "acceptance": "plan.py changed",
     "run": ["python -m pytest tests/test_planner_contention.py"],
     "writable": ["src/clams/planner/plan.py"], "forbidden": [],
     "depends_on": []},
    {"title": "write docs", "objective": "add guide",
     "acceptance": "guide exists",
     "run": ["test -f docs/guide.md && echo ok"],
     "writable": ["docs/**"], "forbidden": [], "depends_on": []},
]})


def test_plan_workflow_serializes_contending_task_and_warns(db):
    holder = _workflow(db, "wf-holder")
    repo_contention.record_touches(db, holder, ["src/clams/planner/plan.py"])
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "build a thing", 1)

    status = plan_workflow(db, ScriptedP([PLAN_JSON]),
                           Settings(_env_file=None), wf, "o/r")

    assert status == "running"
    tasks = repo_tasks.list_tasks(db, wf)
    # the contending task was ordered after the non-contending one
    assert [t["title"] for t in tasks] == ["write docs", "edit planner"]
    contender = tasks[1]
    assert contender["sequence_index"] == 2
    assert json.loads(contender["depends_on"]) == [1]
    # the warning landed in the plan output: stored plan JSON ...
    stored = json.loads(
        repo_workflows.get_workflow(db, wf)["plan_json"])
    assert stored["contention_warnings"] and "wf-holder" in \
        stored["contention_warnings"][0]
    assert [t["title"] for t in stored["tasks"]] == ["write docs",
                                                     "edit planner"]
    # ... and the workflow's event trail
    rows = db.execute(
        "SELECT message FROM events WHERE scope='workflow' AND ref=? "
        "AND level='warn' AND message LIKE 'contention:%'", (wf,)).fetchall()
    assert len(rows) == 1
    assert "edit planner" in rows[0]["message"]


def test_plan_workflow_unchanged_without_contention(db):
    _workflow(db, "wf-holder")
    repo_contention.record_touches(db, "wf-holder", ["src/other.py"])
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "build a thing", 1)

    status = plan_workflow(db, ScriptedP([PLAN_JSON]),
                           Settings(_env_file=None), wf, "o/r")

    assert status == "running"
    tasks = repo_tasks.list_tasks(db, wf)
    assert [t["title"] for t in tasks] == ["edit planner", "write docs"]
    stored = json.loads(
        repo_workflows.get_workflow(db, wf)["plan_json"])
    assert "contention_warnings" not in stored
    rows = db.execute(
        "SELECT 1 FROM events WHERE scope='workflow' AND ref=? "
        "AND message LIKE 'contention:%'", (wf,)).fetchall()
    assert rows == []
