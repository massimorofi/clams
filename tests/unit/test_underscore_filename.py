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
