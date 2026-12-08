"""Patch-existing-code classifier and applicability-aware retrieval.

Proves :mod:`clams.planner.patch_classifier`:

* a task marked ``patch`` (or whose writable targets already exist, or
  whose wording says so) is classified as patching existing code;
* a task that **creates new code** — marked greenfield or worded as new
  files from scratch — is *not* classified as patching existing code;
* :func:`select_learnings_for_task` retrieves, for a patching task, the
  validated learnings whose applicability context matches the task, and
  rejects the ones whose context does not; a new-code task retrieves
  nothing even when a matching learning exists.
"""
from __future__ import annotations

import sqlite3

import pytest

from clams.db import repo_learnings as rl
from clams.planner import patch_classifier as pc

RUNNER_PATH = "src/db/repo_learnings.py"

RUNNER_CONTEXT = {
    "paths": [RUNNER_PATH],
    "tool": "pytest",
    "failure_kind": "test_failure",
}

FRONTEND_CONTEXT = {
    "paths": ["frontend/**"],
    "tool": "npm",
    "failure_kind": "build_failure",
}


@pytest.fixture()
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    rl.ensure_schema(conn)
    yield conn
    conn.close()


def _patch_task(**overrides) -> dict:
    task = {
        "task_kind": "patch",
        "objective": "Fix the flaky learning test",
        "acceptance": "the saved failing invocation reruns green",
        "writable": [RUNNER_PATH],
        "run": ["python -m pytest tests/unit -q"],
    }
    task.update(overrides)
    return task


def _new_code_task(**overrides) -> dict:
    task = {
        "task_kind": "greenfield",
        "objective": "Add new modules as new files",
        "acceptance": "the new package imports cleanly",
        "writable": ["src/newmod/**"],
        "run": ["python -m pytest tests/unit -q"],
    }
    task.update(overrides)
    return task


# ----------------------------------------------------------------- classifier

def test_patch_marker_classifies_as_patch_existing_code():
    assert pc.classify_task(_patch_task()) == pc.TASK_PATCH_EXISTING_CODE
    assert pc.is_patch_existing_code(_patch_task()) is True


@pytest.mark.parametrize("kind", ["fix", "refactor", "modify", "repair"])
def test_patch_marker_vocabulary(kind):
    assert pc.classify_task({"task_kind": kind}) == \
        pc.TASK_PATCH_EXISTING_CODE


def test_new_code_task_is_not_patch_existing_code():
    """Acceptance: creating new code is not classified as patching."""
    assert pc.classify_task(_new_code_task()) == pc.TASK_NEW_CODE
    assert pc.is_patch_existing_code(_new_code_task()) is False


def test_greenfield_marker_wins_over_existing_targets(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "runner.py").write_text("print('working code')\n")
    task = _new_code_task(task_kind="greenfield",
                          writable=["src/runner.py"],
                          workspace=str(tmp_path))
    assert pc.is_patch_existing_code(task) is False


def test_existing_writable_target_classifies_as_patch(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "runner.py").write_text("print('working code')\n")
    # no marker, and wording with no cue either way: the existing target
    # alone must decide that this task patches working code
    task = {"objective": "Adjust the runner", "acceptance": "checks pass",
            "writable": ["src/runner.py"], "workspace": str(tmp_path)}
    assert pc.is_patch_existing_code(task) is True


def test_wording_decides_without_marker_or_workspace():
    assert pc.is_patch_existing_code(
        {"objective": "Patch the runner to fix the crash",
         "acceptance": "tests pass"}) is True
    assert pc.is_patch_existing_code(
        {"objective": "Create a new module from scratch",
         "acceptance": "new files only"}) is False
    # undecided wording defaults to new code: learnings stay withheld
    assert pc.classify_task({"objective": "Translate the README",
                             "acceptance": "docs updated"}) == pc.TASK_NEW_CODE


def test_brief_object_with_task_kind_is_classified():
    from clams import contracts
    brief = contracts.Brief(objective="Patch the runner",
                            acceptance="tests pass", run=["pytest -q"],
                            writable=[RUNNER_PATH], repo="o/r",
                            task_kind="patch")
    assert pc.is_patch_existing_code(brief) is True


# ------------------------------------------------------- applicability context

def test_task_applicability_context_from_writable_and_run():
    context = pc.task_applicability_context(_patch_task())
    assert context["paths"] == [RUNNER_PATH]
    assert context["command"] == "python -m pytest tests/unit -q"


# --------------------------------------------------------------- retrieval

def _validated(db, applicability, text="keep the diff minimal"):
    return rl.insert_learning(db, rl.SOURCE_EXECUTOR, text,
                              status=rl.STATUS_DONE,
                              applicability=applicability)


def test_matching_validated_learning_is_selected(db):
    learning_id = _validated(db, RUNNER_CONTEXT)
    selected = pc.select_learnings_for_task(db, _patch_task())
    assert [row["id"] for row in selected] == [learning_id]


def test_non_matching_learning_is_rejected(db):
    _validated(db, FRONTEND_CONTEXT, text="frontend lesson")
    assert pc.select_learnings_for_task(db, _patch_task()) == []


def test_new_code_task_retrieves_nothing_even_when_context_matches(db):
    _validated(db, RUNNER_CONTEXT)
    task = _new_code_task()
    task.pop("task_kind")  # wording alone: "Add new modules as new files"
    assert pc.select_learnings_for_task(db, task) == []
    assert pc.select_learnings_for_task(db, _new_code_task()) == []


def test_pending_learning_is_not_retrieved(db):
    rl.insert_learning(db, rl.SOURCE_EXECUTOR, "not yet verified",
                       status=rl.STATUS_PENDING, applicability=RUNNER_CONTEXT)
    assert pc.select_learnings_for_task(db, _patch_task()) == []
