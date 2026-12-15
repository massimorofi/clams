"""Planner writable-scope composition.

Two planner mistakes the composition path now prevents:

(a) emitting a generic writable template regardless of the repository —
    each task's allowlist is derived from the repo's actual top-level
    layout and the file locations the spec names; and
(b) re-dispatching the same brief against the same allowlist after a gate
    failure whose only failed check is ``scope`` while every functional
    check passed — the allowlist is repaired (or the offending file is
    reassigned to its owning task) instead.
"""
from __future__ import annotations

import json

from clams.claudio_client import ChatResponse
from clams.config import Settings
from clams.contracts import PlanTask
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner import deliverable_scope
from clams.planner.plan import build_brief, plan_workflow


class ScriptedP:
    def __init__(self, replies):
        self.replies = list(replies)

    def chat(self, message, **kw):
        r = self.replies.pop(0)
        return ChatResponse(run_id="r", session_id="s", final_output=r,
                            usage={})


def _repo(tmp_path):
    """A checkout whose top level is src/ tests/ docs/ frontend/ + files."""
    ws = tmp_path / "repo"
    for d in ("src/engine", "tests/unit", "docs", "frontend"):
        (ws / d).mkdir(parents=True)
    (ws / "pyproject.toml").write_text("[project]\nname = 'engine'\n")
    (ws / "README.md").write_text("# engine\n")
    return ws


def _pt(**over):
    base = dict(
        title="fix core",
        objective="Fix src/engine/core.py parsing",
        acceptance="`python -m pytest -q tests/unit/test_core.py` exits 0",
        run=["python -m pytest -q tests/unit/test_core.py"],
        writable=["src/**", "tests/**", "docs/**", "frontend/**"],
        forbidden=[], depends_on=[])
    base.update(over)
    return PlanTask(**base)


def _wf(db, ws=None):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "fix the engine", 1)
    if ws is not None:
        db.execute("UPDATE workflows SET workspace_path=? WHERE workflow_id=?",
                   (str(ws), wf))
    return wf


def _plan_json(**over):
    task = {"title": "fix core",
            "objective": "Fix src/engine/core.py parsing",
            "acceptance": "`python -m pytest -q tests/unit/test_core.py` exits 0",
            "run": ["python -m pytest -q tests/unit/test_core.py"],
            "writable": ["src/**", "tests/**", "docs/**", "frontend/**"],
            "forbidden": [], "depends_on": []}
    task.update(over)
    return json.dumps({"tasks": [task]})


def _gate_checks(violations, cmd_ok=True):
    """A gate evidence check list: functional checks pass, scope fails."""
    return [
        {"cmd": "python -m pytest -q tests/unit/test_core.py", "ok": cmd_ok,
         "exit": 0 if cmd_ok else 1},
        {"check": "commits", "ok": True, "count": 1},
        {"check": "scope", "ok": False,
         "changed": ["src/engine/core.py", *violations],
         "violations": list(violations)},
        {"check": "clean_tree", "ok": True},
    ]


# ---------------------------------------------------------------------------
# (a) the allowlist is derived from the repo layout + the spec's file locations
# ---------------------------------------------------------------------------

def test_top_level_layout_reads_the_actual_repo_layout(tmp_path):
    ws = _repo(tmp_path)
    assert deliverable_scope.top_level_layout(ws) == [
        "README.md", "docs", "frontend", "pyproject.toml", "src", "tests"]
    assert deliverable_scope.top_level_layout(tmp_path / "missing") == []


def test_writable_allowlist_derived_from_layout_and_spec_files(tmp_path):
    layout = deliverable_scope.top_level_layout(_repo(tmp_path))
    brief = build_brief(_pt(), "o/r", "main", Settings(_env_file=None),
                        repo_layout=layout)
    # the spec touches src/ and tests/ only: docs/** and frontend/** were
    # declared but are not part of this task's derived allowlist
    assert brief["writable"] == ["src/**", "tests/**"]


def test_generic_template_replaced_by_repo_layout(tmp_path):
    # a Ruby-shaped repo: top level is lib/ spec/, no src/ or tests/ at all
    ws = tmp_path / "rb"
    (ws / "lib" / "app").mkdir(parents=True)
    (ws / "spec").mkdir()
    (ws / "Gemfile").write_text("gem 'rails'\n")
    layout = deliverable_scope.top_level_layout(ws)
    pt = _pt(objective="Fix lib/app/orders.rb pricing",
             acceptance="`bundle exec rspec spec/orders_spec.rb` exits 0",
             run=["bundle exec rspec spec/orders_spec.rb"],
             writable=["src/**", "tests/**"])
    brief = build_brief(pt, "o/r", "main", Settings(_env_file=None),
                        repo_layout=layout)
    # the generic src/tests template is gone; the repo's real layout won
    assert brief["writable"] == ["lib/**", "spec/**"]


def test_allowlist_drops_paths_outside_the_actual_layout(tmp_path):
    layout = deliverable_scope.top_level_layout(_repo(tmp_path))
    pt = _pt(objective="Fix src/engine/core.py and lib/old.py")
    brief = build_brief(pt, "o/r", "main", Settings(_env_file=None),
                        repo_layout=layout)
    assert "src/**" in brief["writable"]
    assert not any(p.startswith("lib") for p in brief["writable"])


def test_declared_globs_kept_when_repo_layout_unknown():
    # no checkout -> nothing to ground against -> the declared globs stand
    brief = build_brief(_pt(), "o/r", "main", Settings(_env_file=None))
    assert brief["writable"] == ["src/**", "tests/**", "docs/**",
                                 "frontend/**"]


def test_plan_workflow_composes_derived_allowlist(db, tmp_path):
    ws = _repo(tmp_path)
    wf = _wf(db, ws)
    status = plan_workflow(db, ScriptedP([_plan_json()]),
                           Settings(_env_file=None), wf, "o/r")
    assert status == "running"
    task = repo_tasks.list_tasks(db, wf)[0]
    assert json.loads(task["brief_json"])["writable"] == ["src/**",
                                                           "tests/**"]


# ---------------------------------------------------------------------------
# (b) a scope-only gate failure repairs the allowlist / reassigns the file
# ---------------------------------------------------------------------------

def test_scope_only_gate_failure_repairs_the_allowlist():
    checks = _gate_checks(["docs/guide.md"])
    assert deliverable_scope.is_scope_only_failure(checks)
    repair = deliverable_scope.repair_scope_only_failure(
        {"writable": ["src/**"]}, checks)
    assert repair.action == deliverable_scope.REPAIR_ALLOWLIST
    assert repair.repaired == ["docs/guide.md"]
    # the retry is never the same brief against the same list
    assert repair.writable == ["src/**", "docs/**"]


def test_scope_only_gate_failure_reassigns_file_to_owning_task():
    checks = _gate_checks(["frontend/app.ts"])
    repair = deliverable_scope.repair_scope_only_failure(
        {"writable": ["src/**"]}, checks,
        siblings=[{"task_id": "t2", "writable": ["frontend/**"],
                   "forbidden": []}])
    assert repair.action == deliverable_scope.REASSIGN
    assert repair.reassigned == [{"file": "frontend/app.ts", "owner": "t2"}]
    # the file belongs to t2; this task's allowlist must not grow to take it
    assert "frontend/**" not in repair.writable


def test_functional_check_failure_is_not_scope_only():
    checks = _gate_checks(["docs/guide.md"], cmd_ok=False)
    assert not deliverable_scope.is_scope_only_failure(checks)
    # and the composition path leaves the allowlist alone for it
    brief = build_brief(_pt(writable=["src/**"]), "o/r", "main",
                        Settings(_env_file=None), scope_failure=checks)
    assert brief["writable"] == ["src/**"]


def test_build_brief_repairs_allowlist_on_scope_only_failure():
    checks = _gate_checks(["docs/guide.md"])
    brief = build_brief(_pt(writable=["src/**"]), "o/r", "main",
                        Settings(_env_file=None), scope_failure=checks)
    assert brief["writable"] == ["src/**", "docs/**"]


def test_replan_repairs_allowlist_instead_of_replaying_same_list(db, tmp_path):
    ws = _repo(tmp_path)
    wf = _wf(db, ws)
    prior_brief = {"objective": "Fix src/engine/core.py parsing",
                   "acceptance": "tests pass", "run": ["pytest -q"],
                   "writable": ["src/**"], "forbidden": []}
    tid = repo_tasks.create_task(db, wf, 1, "fix core",
                                 prior_brief["objective"],
                                 prior_brief["acceptance"], prior_brief)
    result = json.dumps({"evidence": {
        "checks": _gate_checks(["docs/guide.md"])}})
    db.execute("UPDATE tasks SET status='failed', result_json=? "
               "WHERE task_id=?", (result, tid))
    # the replan re-proposes the same title with the same generic list
    status = plan_workflow(db, ScriptedP([_plan_json(writable=["src/**"])]),
                           Settings(_env_file=None), wf, "o/r")
    assert status == "running"
    task = repo_tasks.list_tasks(db, wf)[0]
    writable = json.loads(task["brief_json"])["writable"]
    # derived from the layout+spec AND repaired for the file that broke
    # scope last time — not the prior task's same ["src/**"] list
    assert "docs/**" in writable
    assert writable != ["src/**"]
