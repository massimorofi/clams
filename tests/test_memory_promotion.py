"""Memory promotion: a finished workflow's durable facts reach project_memories.

Drives a fake workflow through the *production* path only —
``clams.planner.review.apply_event`` for the task result and the terminal
transition it triggers (no direct ``learn`` seeding of ``project_memories``)
— and asserts:

* the terminal transition creates ``project_memories`` rows (goal + outcome,
  checkpoint sha, repo/base ref, conventions learned);
* with ``memory_promote=False`` the terminal transition creates zero rows and
  ``BuiltinContextProvider.recall()`` returns ``[]``;
* re-running the terminal hook on the same workflow leaves the row count
  unchanged (the upsert keyed by ``(project_key, kind, key)`` dedupes);
* a ``learn()`` that raises never breaks ``review_workflow`` or the planner
  cycle.
"""
from __future__ import annotations

from clams import contracts
from clams.config import Settings
from clams.context.events import ContextEvent
from clams.context.promote import promote_workflow_memory
from clams.context.providers.builtin import BuiltinContextProvider
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner.review import apply_event, review_workflow


def _memory_rows(db):
    return db.execute(
        "SELECT kind, key, value FROM project_memories ORDER BY kind, key"
    ).fetchall()


def _drive_to_terminal(db, s, *, outcome="success"):
    """One-task workflow taken intake -> dispatched -> started -> result,
    every step through ``apply_event`` (the entry the planner loop uses for
    every ``clams:events`` message), ending in a terminal workflow."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "ship the widget")
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "ship it", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "trunk"}
    t = repo_tasks.create_task(db, wf, 1, "t1", "ship it", "a", brief,
                               max_attempts=s.max_attempts)
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t, 120)
    a, tok = row["attempt"], row["lease_token"]
    started = contracts.TaskStarted(task_id=t, attempt=a, lease_token=tok,
                                    executor_id="e1", session_ref="sess-1")
    assert apply_event(db, started, "m1", s) == "applied"
    evidence = {"passed": outcome == "success", "summary": "did the thing"}
    if outcome == "success":
        # a real executor records its run checks; the fix-verification gate
        # reads them to let the workflow reach 'done' (clams/fixgate.py)
        evidence["checks"] = [{"check": "run", "cmd": "echo x", "exit": 0,
                               "output_tail": "done"}]
    result = contracts.TaskResult(
        task_id=t, attempt=a, lease_token=tok, outcome=outcome,
        evidence=evidence,
        commit_sha="deadbeefcafe" if outcome == "success" else "",
        branch="clams/x", changed_files=["src/a.py"], log_tail="done",
        session_ref="sess-1")
    assert apply_event(db, result, "m2", s) == "applied"
    return wf, t


def test_terminal_transition_creates_project_memories(db):
    """The production terminal transition promotes the workflow's facts."""
    s = Settings(_env_file=None)
    assert s.memory_promote
    wf, _ = _drive_to_terminal(db, s)
    assert repo_workflows.get_workflow(db, wf)["status"] == "done"

    rows = _memory_rows(db)
    assert rows, "the terminal transition must promote durable facts"
    by_key = {r["key"]: r for r in rows}
    # goal + outcome
    outcome_row = by_key[f"workflow:{wf}:outcome"]
    assert outcome_row["kind"] == "objective"
    assert "ship the widget" in outcome_row["value"]
    assert "done" in outcome_row["value"]
    # checkpoint sha (the success commit)
    assert "deadbeefcafe" in by_key[f"workflow:{wf}:checkpoint"]["value"]
    # repo / base ref
    base_row = by_key[f"workflow:{wf}:base-ref"]
    assert "o/r" in base_row["value"] and "trunk" in base_row["value"]
    # every row is scoped to the project and the workflow
    for r in db.execute("SELECT workflow_id, project_key FROM "
                        "project_memories").fetchall():
        assert r["workflow_id"] == wf and r["project_key"] == "o/r"
    # and recall() surfaces them
    recalled = BuiltinContextProvider(db, s).recall(wf)
    assert len(recalled) == len(rows)


def test_conventions_learned_are_promoted(db):
    """Convention events in the workflow's tier-1 log become memories."""
    s = Settings(_env_file=None)
    wf, _ = _drive_to_terminal(db, s)
    provider = BuiltinContextProvider(db, s)
    provider.append(ContextEvent.build(
        "convention", "tests run via uv", "The repo runs tests with `uv run pytest`.",
        workflow_id=wf))
    before = len(_memory_rows(db))

    promote_workflow_memory(db, wf, s)

    rows = _memory_rows(db)
    assert len(rows) == before + 1
    conv = [r for r in rows if r["kind"] == "convention"]
    assert any("uv run pytest" in r["value"] for r in conv)
    # re-running stays idempotent for the convention too
    promote_workflow_memory(db, wf, s)
    assert len(_memory_rows(db)) == len(rows)


def test_promotion_disabled_creates_no_rows_and_recall_is_empty(db):
    """memory_promote=False: the terminal transition writes nothing and a
    disabled promotion reads as 'nothing to recall', never as an error."""
    s = Settings(_env_file=None, memory_promote=False)
    wf, _ = _drive_to_terminal(db, s)
    assert repo_workflows.get_workflow(db, wf)["status"] == "done"
    assert _memory_rows(db) == []
    assert BuiltinContextProvider(db, s).recall(wf) == []


def test_re_running_the_terminal_hook_is_idempotent(db):
    """The upsert keyed by (project_key, kind, key) dedupes: re-running the
    hook on the same workflow leaves the row count unchanged."""
    s = Settings(_env_file=None)
    wf, _ = _drive_to_terminal(db, s)
    first = _memory_rows(db)
    assert first
    promote_workflow_memory(db, wf, s)
    promote_workflow_memory(db, wf, s)
    assert _memory_rows(db) == first


def test_failed_terminal_still_promotes_without_checkpoint(db):
    """A blocked/failed workflow promotes its outcome fact; with no success
    there is no checkpoint sha to promote."""
    s = Settings(_env_file=None, max_attempts=1, max_replans=0)
    wf, _ = _drive_to_terminal(db, s, outcome="failed")
    assert repo_workflows.get_workflow(db, wf)["status"] == "blocked"
    by_key = {r["key"]: r for r in _memory_rows(db)}
    assert "blocked" in by_key[f"workflow:{wf}:outcome"]["value"]
    assert f"workflow:{wf}:checkpoint" not in by_key


def test_raising_learn_never_breaks_review_or_the_cycle(db, monkeypatch):
    """Same convention as the improvements analyzer: learn() may raise
    anything; the task result still applies, the workflow still reaches its
    terminal state, and review_workflow / the hook swallow the failure."""
    s = Settings(_env_file=None)

    def boom(self, *args, **kwargs):
        raise RuntimeError("memory store on fire")

    monkeypatch.setattr(BuiltinContextProvider, "learn", boom)

    wf, t = _drive_to_terminal(db, s)
    assert repo_tasks.get_task(db, t)["status"] == "success"
    assert repo_workflows.get_workflow(db, wf)["status"] == "done"
    assert _memory_rows(db) == []
    # the planner cycle keeps turning: re-review of the terminal workflow and
    # a direct hook call must not raise either
    review_workflow(db, wf, s)
    promote_workflow_memory(db, wf, s)
