"""Gate/test-contract collection invariants (#494, #506).

The gate evaluates this track with two commands:

1. ``python -m pytest -q tests/unit`` — must exit 0 with every suite of the
   track collected; the #494 collision was ``test_budget_warning.py``
   existing twice (``tests/`` and ``tests/unit/``), which made collection
   abort with a duplicate-basename import error.
2. ``python -m pytest -q tests -k "<area> or ...>"`` — must select at least
   one test per listed area.

Both properties are about *names and locations*, so a later rename or move
breaks the gate commands silently. These tests pin the two properties
statically (no nested pytest run): every collected test basename is unique,
and every gate area keyword is carried by at least one real test file.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

#: the collected trees, mirroring [tool.pytest.ini_options].testpaths
TESTPATHS = ("tests/unit", "tests/contract", "tests/integration",
             "tests/chaos", "tests_admin")

#: the twelve area keywords of the gate's -k selection command
GATE_AREAS = (
    "gate_env_setup", "taxonomy", "exit_137", "clean_tree",
    "untracked_or_ignored", "baseline_preexisting", "underscore_filename",
    "pre_dispatch", "semantics_check", "frontend_runner",
    "transcript_budget", "env_failure_not_task",
)


def _test_files() -> list[Path]:
    files: list[Path] = []
    for rel in TESTPATHS:
        base = REPO_ROOT / rel
        if base.is_dir():
            files.extend(sorted(base.rglob("test_*.py")))
    return files


def test_gate_test_contract_no_duplicate_test_basenames():
    """#494: no two collected test modules may share a basename.

    With the default importmode=prepend, two ``test_budget_warning.py`` on
    the collection path raise an import-file-mismatch error and abort the
    whole run; uniqueness across every testpath is what keeps
    ``pytest -q tests/unit`` collectable.
    """
    seen: dict[str, list[str]] = {}
    for f in _test_files():
        seen.setdefault(f.name, []).append(str(f.relative_to(REPO_ROOT)))
    dupes = {name: paths for name, paths in seen.items() if len(paths) > 1}
    assert dupes == {}, f"duplicate test basenames: {dupes}"


def test_gate_test_contract_every_area_keyword_has_a_test_file():
    """Each gate -k area keyword must match at least one real test file.

    ``-k`` matches the whole node id, so a test file whose path contains the
    keyword and that defines at least one ``def test_`` guarantees the area
    selects >=1 test. A rename that drops the keyword from every path would
    silently make the gate's second command select nothing for that area.
    """
    files = _test_files()
    for area in GATE_AREAS:
        carriers = [f for f in files
                    if area in str(f.relative_to(REPO_ROOT))
                    and re.search(r"^def test_", f.read_text(), re.M)]
        assert carriers, (
            f"gate area {area!r} has no test file whose path carries the "
            f"keyword and defines at least one test")


def test_gate_test_contract_focused_location_is_tests_unit():
    """#494: the task contract states exactly one focused-test location."""
    from clams.contracts import FOCUSED_TEST_DIR, is_focused_test_location

    assert FOCUSED_TEST_DIR == "tests/unit"
    assert is_focused_test_location("tests/unit/test_foo.py")
    assert not is_focused_test_location("tests/test_foo.py")


def test_focused_test_location_is_the_single_consolidated_location():
    """#494: the duplicate ``test_budget_warning.py`` files are consolidated.

    The collision was ``tests/test_budget_warning.py`` beside
    ``tests/unit/test_budget_warning.py`` — same basename on the collection
    path, import-file-mismatch, aborted run. The fix is the single focused-
    test location the contract states; this pins both halves of it: the
    contract names ``tests/unit``, and exactly one ``test_budget_warning.py``
    exists under ``tests/`` — in that location. A re-split of the file (or a
    move out of the focused-test dir) fails here, not in collection.
    """
    from clams.contracts import FOCUSED_TEST_DIR, is_focused_test_location

    assert FOCUSED_TEST_DIR == "tests/unit"
    budget = sorted(str(f.relative_to(REPO_ROOT))
                    for f in (REPO_ROOT / "tests").rglob(
                        "test_budget_warning.py"))
    assert budget == [f"{FOCUSED_TEST_DIR}/test_budget_warning.py"]
    assert all(is_focused_test_location(p) for p in budget)
