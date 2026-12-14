"""Harness-scope flag: feature diffs that touch gate/harness files surface.

The gate/harness modules are the code that judges an attempt's work. When a
feature task's diff reaches one of them the change must be deliberate and
visible — not something that emerged from retry pressure. These tests pin
that :func:`clams.executor.scope.check_harness_scope` flags a diff touching
each listed gate/harness file and passes a diff touching only feature files.
"""
from __future__ import annotations

from clams.executor.scope import (HARNESS_GATE_FILES, check_harness_scope,
                                  is_harness_file)


# ------------------------------------------------- each harness file flags
def test_flags_taxonomy():
    ok, flagged = check_harness_scope(["src/clams/taxonomy.py"])
    assert not ok
    assert flagged == ["src/clams/taxonomy.py"]


def test_flags_gate_baseline():
    ok, flagged = check_harness_scope(["src/clams/gate_baseline.py"])
    assert not ok
    assert flagged == ["src/clams/gate_baseline.py"]


def test_flags_pre_gate_semantics():
    ok, flagged = check_harness_scope(["src/clams/pre_gate_semantics.py"])
    assert not ok
    assert flagged == ["src/clams/pre_gate_semantics.py"]


def test_flags_executor_runner():
    ok, flagged = check_harness_scope(["src/clams/executor/runner.py"])
    assert not ok
    assert flagged == ["src/clams/executor/runner.py"]


def test_flags_executor_evidence():
    ok, flagged = check_harness_scope(["src/clams/executor/evidence.py"])
    assert not ok
    assert flagged == ["src/clams/executor/evidence.py"]


def test_flags_db_repo_attempts():
    ok, flagged = check_harness_scope(["src/clams/db/repo_attempts.py"])
    assert not ok
    assert flagged == ["src/clams/db/repo_attempts.py"]


def test_flags_db_repo_tasks():
    ok, flagged = check_harness_scope(["src/clams/db/repo_tasks.py"])
    assert not ok
    assert flagged == ["src/clams/db/repo_tasks.py"]


def test_flags_every_listed_harness_file():
    """One diff touching all seven: every one of them is flagged."""
    diff = [f"src/clams/{name}" for name in HARNESS_GATE_FILES]
    ok, flagged = check_harness_scope(diff)
    assert not ok
    assert sorted(flagged) == sorted(diff)


# ------------------------------------------------------- feature diffs pass
def test_feature_only_diff_passes():
    diff = ["src/clams/executor/scope.py", "src/clams/planner/plan.py",
            "tests/unit/test_plan.py", "README.md"]
    ok, flagged = check_harness_scope(diff)
    assert ok
    assert flagged == []


def test_empty_diff_passes():
    ok, flagged = check_harness_scope([])
    assert ok
    assert flagged == []


# --------------------------------------------------------- mixed and edges
def test_mixed_diff_flags_only_harness_files():
    diff = ["src/clams/planner/plan.py", "src/clams/db/repo_tasks.py",
            "tests/unit/test_plan.py", "src/clams/executor/evidence.py"]
    ok, flagged = check_harness_scope(diff)
    assert not ok
    assert flagged == ["src/clams/db/repo_tasks.py",
                       "src/clams/executor/evidence.py"]


def test_no_substring_false_positives():
    """Component-wise matching: lookalike names are feature code."""
    for path in ("tests/unit/test_taxonomy.py",
                 "src/clams/taxonomy_helpers.py",
                 "src/notexecutor/runner.py",
                 "src/clams/db/repo_tasks_archive.md",
                 "docs/gate_baseline_notes.md"):
        assert not is_harness_file(path), path
    ok, flagged = check_harness_scope(
        ["tests/unit/test_taxonomy.py", "src/clams/taxonomy_helpers.py"])
    assert ok and flagged == []


def test_bare_root_level_harness_name_flags():
    """``**/taxonomy.py``-style breadth: a copy outside src/clams still flags."""
    assert is_harness_file("taxonomy.py")
    assert is_harness_file("vendor/old/executor/runner.py")
    ok, flagged = check_harness_scope(["taxonomy.py"])
    assert not ok
    assert flagged == ["taxonomy.py"]
