"""#506: Python test filenames derived from task slugs use underscores.

Hyphens are illegal in Python module names: ``test_task-prompt-requirements.py``
could not be imported and was silently skipped by unittest discovery. Slug
conversion now sanitizes ``-`` to ``_``, and this file is the naming-convention
check over ``tests/`` the issue asked for.
"""
from __future__ import annotations

from pathlib import Path

from clams.contracts import (FOCUSED_TEST_DIR, focused_test_path,
                             is_focused_test_location, python_test_filename)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_underscore_filename_slug_to_filename():
    assert python_test_filename("task-prompt-requirements") == \
        "test_task_prompt_requirements.py"
    assert python_test_filename("writable-glob-validation") == \
        "test_writable_glob_validation.py"
    assert python_test_filename("fix gate: env!") == \
        "test_fix_gate_env.py"
    assert python_test_filename("already_tested") == "test_already_tested.py"
    assert python_test_filename("") == ""


def test_underscore_filename_no_hyphenated_test_files():
    """Naming-convention check over tests/ (#506): no test module may carry
    a hyphen — it cannot be imported as a Python module."""
    offenders = sorted(str(p.relative_to(REPO_ROOT))
                       for p in REPO_ROOT.glob("tests/**/test_*.py")
                       if "-" in p.name)
    assert offenders == []


def test_underscore_filename_focused_location_helpers():
    assert focused_test_path("test_foo.py") == f"{FOCUSED_TEST_DIR}/test_foo.py"
    assert focused_test_path("tests/test_foo.py") == \
        f"{FOCUSED_TEST_DIR}/test_foo.py"
    assert focused_test_path(f"{FOCUSED_TEST_DIR}/bar") == \
        f"{FOCUSED_TEST_DIR}/bar.py"
    assert is_focused_test_location(f"{FOCUSED_TEST_DIR}/test_foo.py")
    assert not is_focused_test_location("tests/test_foo.py")
    assert not is_focused_test_location("")


def test_underscore_filename_focused_path_underscores_slug_derived_names():
    """#506 wiring: the expected path the gate prints is always importable.

    A task slug is hyphenated; a focused test derived from one arrives at
    ``focused_test_path`` hyphenated too. The path helper routes the
    basename through the same sanitizer as ``python_test_filename``, so
    the location the contract demands is a valid Python module name.
    """
    assert focused_test_path("test-budget-warning.py") == \
        f"{FOCUSED_TEST_DIR}/test_budget_warning.py"
    assert focused_test_path("tests/test-fix-gate-env.py") == \
        f"{FOCUSED_TEST_DIR}/test_fix_gate_env.py"
    assert focused_test_path("task-prompt-requirements") == \
        f"{FOCUSED_TEST_DIR}/task_prompt_requirements.py"


def test_underscore_filename_gate_rejection_names_importable_path():
    """End-to-end pin of the #506 wiring through the add-tests gate check.

    A task declaring its focused test at a hyphenated path outside
    ``tests/unit`` is rejected (#494), and the expected path in the
    rejection must be the underscored, importable name — the message the
    executor acts on can never demand a file Python cannot import.
    """
    from clams.gate_add_tests import check_add_tests_task

    task = {
        "title": "Add tests for the budget warning",
        "objective": "add tests covering the budget warning threshold",
        "acceptance": "focused tests execute",
        "test_file": "tests/test-budget-warning.py",
        "run": ["python3 -m pytest tests/unit/test_budget_warning.py -q"],
    }
    result = check_add_tests_task(task)
    assert result["accepted"] is False
    assert result["rejections"][0]["criterion"] == "focused_test_location"
    expected = f"{FOCUSED_TEST_DIR}/test_budget_warning.py"
    assert expected in result["reason"]
    assert "-" not in expected


def test_underscore_filename_focused_path_wired_to_sanitizer():
    """Static pin: ``focused_test_path`` keeps routing through the #506
    sanitizer. A future edit that re-inlines the basename handling would
    silently restore the hyphenated-expected-path bug, so the call edge
    itself is pinned here."""
    import inspect

    from clams.contracts import focused_test_path as _ftp

    src = inspect.getsource(_ftp)
    assert "_slug_to_module_stem" in src
