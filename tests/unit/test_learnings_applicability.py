"""Applicability context on validated learnings, and its matching rules.

Proves the contract added to :mod:`clams.db.repo_learnings`:

* a learning can carry **applicability context** — affected ``paths`` and
  ``symbols``, the ``tool``/``command`` it was earned under, and the
  ``failure_kind`` it guards against — at insert time or attached later
  via :func:`record_applicability`;
* :func:`applicability_matches` decides per dimension: a dimension the
  learning declares must be satisfied by the task (paths glob/prefix
  overlap, symbols overlap, tool/failure_kind equal, command token
  overlap); a dimension only one side declares constrains nothing;
* a learning with **no** applicability context matches no task;
* :func:`select_applicable_learnings` retrieves the *validated* (``done``)
  learnings whose context matches a task context — matching pending
  learnings stay out until they are verified.
"""
from __future__ import annotations

import sqlite3

import pytest

from clams.db import repo_learnings as rl


@pytest.fixture()
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    rl.ensure_schema(conn)
    yield conn
    conn.close()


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


def _validated(conn, text="keep the diff minimal", applicability=RUNNER_CONTEXT,
               source=rl.SOURCE_EXECUTOR):
    return rl.insert_learning(conn, source, text, status=rl.STATUS_DONE,
                              applicability=applicability)


# ------------------------------------------------------------------- storage

def test_insert_stores_applicability_context(db):
    learning_id = _validated(db)
    row = rl.get_learning(db, learning_id)
    assert rl.applicability_of(row) == RUNNER_CONTEXT


def test_insert_once_stores_applicability_context(db):
    learning_id = rl.insert_learning_once(
        db, rl.SOURCE_PLANNER, "dedupe me", external_id="ext-1",
        status=rl.STATUS_DONE, applicability={"paths": ["src/a.py"]})
    row = rl.get_learning(db, learning_id)
    assert rl.applicability_of(row) == {"paths": ["src/a.py"]}


def test_record_applicability_attaches_later_and_clears(db):
    learning_id = rl.insert_learning(db, rl.SOURCE_EXECUTOR, "late context")
    assert rl.applicability_of(rl.get_learning(db, learning_id)) == {}
    assert rl.record_applicability(db, learning_id, RUNNER_CONTEXT) is True
    assert rl.applicability_of(rl.get_learning(db, learning_id)) == \
        RUNNER_CONTEXT
    assert rl.record_applicability(db, learning_id, None) is True
    assert rl.applicability_of(rl.get_learning(db, learning_id)) == {}
    assert rl.record_applicability(db, 99999, RUNNER_CONTEXT) is False


def test_empty_and_unknown_dimensions_are_dropped(db):
    learning_id = rl.insert_learning(
        db, rl.SOURCE_EXECUTOR, "cleaned",
        applicability={"paths": ["", "  "], "bogus_key": "x"})
    assert rl.get_learning(db, learning_id)["applicability"] is None


def test_list_learnings_exposes_applicability(db):
    _validated(db)
    rows = rl.list_learnings(db)
    assert rl.applicability_of(rows[0]) == RUNNER_CONTEXT


# ------------------------------------------------------------------- matching

def test_matches_when_context_overlaps_task():
    assert rl.applicability_matches(RUNNER_CONTEXT,
                                    {"paths": [RUNNER_PATH]}) is True


def test_rejects_when_paths_do_not_overlap():
    assert rl.applicability_matches(FRONTEND_CONTEXT,
                                    {"paths": [RUNNER_PATH]}) is False


def test_path_prefix_and_glob_apply_to_files_underneath():
    assert rl.applicability_matches({"paths": ["src/db"]},
                                    {"paths": [RUNNER_PATH]}) is True
    assert rl.applicability_matches({"paths": ["src/db/**"]},
                                    {"paths": [RUNNER_PATH]}) is True


def test_undeclared_dimensions_constrain_nothing():
    # the learning names a tool the task does not declare: unconstrained.
    assert rl.applicability_matches({"tool": "pytest"}, {}) is True
    # the task declares a tool the learning does not: also unconstrained.
    assert rl.applicability_matches({"paths": [RUNNER_PATH]},
                                    {"paths": [RUNNER_PATH],
                                     "tool": "npm"}) is True
    # both declare it and they differ: rejected.
    assert rl.applicability_matches({"tool": "pytest"},
                                    {"tool": "npm"}) is False


def test_command_matches_by_token_overlap():
    assert rl.applicability_matches(
        {"command": "pytest tests/unit"},
        {"command": "python -m pytest tests/unit -q"}) is True
    assert rl.applicability_matches(
        {"command": "npm run build"},
        {"command": "python -m pytest tests/unit -q"}) is False


def test_symbols_must_overlap_and_failure_kind_must_equal():
    assert rl.applicability_matches(
        {"symbols": ["insert_learning"]},
        {"symbols": ["insert_learning", "get_learning"]}) is True
    assert rl.applicability_matches(
        {"symbols": ["insert_learning"]},
        {"symbols": ["set_status"]}) is False
    assert rl.applicability_matches(
        {"failure_kind": "test_failure"},
        {"failure_kind": "TEST_FAILURE"}) is True
    assert rl.applicability_matches(
        {"failure_kind": "test_failure"},
        {"failure_kind": "build_failure"}) is False


def test_learning_without_applicability_matches_no_task():
    assert rl.applicability_matches(None, {"paths": ["a.py"]}) is False
    assert rl.applicability_matches({}, {"paths": ["a.py"]}) is False
    assert rl.applicability_matches({"bogus_key": 1}, {"paths": ["a.py"]}) \
        is False


# ------------------------------------------------------------------ retrieval

def test_select_applicable_learnings_selects_matching_rejects_other(db):
    good = _validated(db, text="matching lesson", applicability=RUNNER_CONTEXT)
    _validated(db, text="unrelated lesson", applicability=FRONTEND_CONTEXT)
    selected = rl.select_applicable_learnings(db, {"paths": [RUNNER_PATH]})
    assert [row["id"] for row in selected] == [good]
    assert selected[0]["text"] == "matching lesson"


def test_select_only_returns_validated_learnings(db):
    _validated(db)
    rl.insert_learning(db, rl.SOURCE_EXECUTOR, "pending lesson",
                       status=rl.STATUS_PENDING,
                       applicability=RUNNER_CONTEXT)
    selected = rl.select_applicable_learnings(db, {"paths": [RUNNER_PATH]})
    assert [row["text"] for row in selected] == ["keep the diff minimal"]


def test_select_skips_learnings_without_applicability(db):
    rl.insert_learning(db, rl.SOURCE_EXECUTOR, "legacy lesson",
                       status=rl.STATUS_DONE)
    assert rl.select_applicable_learnings(db, {"paths": [RUNNER_PATH]}) == []


def test_select_honours_source_and_limit(db):
    _validated(db, text="executor lesson")
    _validated(db, text="planner lesson", source=rl.SOURCE_PLANNER)
    both = rl.select_applicable_learnings(db, {"paths": [RUNNER_PATH]})
    assert len(both) == 2
    planner_only = rl.select_applicable_learnings(
        db, {"paths": [RUNNER_PATH]}, source=rl.SOURCE_PLANNER)
    assert [row["text"] for row in planner_only] == ["planner lesson"]
    assert len(rl.select_applicable_learnings(
        db, {"paths": [RUNNER_PATH]}, limit=1)) == 1
