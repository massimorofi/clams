"""Merge/deliverable guidance: a change that touches test files must confirm,
before landing, that those files stay runnable and collectable by the
project's test runner.

The requirement lives in a module-level string constant of ``clams.prompts``
(``TEST_COLLECTABILITY_REQUIREMENT``, folded into the ``TASK_REQUIREMENTS``
guidance value) — not merely as a comment — and
``clams.planner.deliverable_scope`` validation must accept a task prompt that
carries it.

This file is deliberately named with underscores only: a hyphenated test
filename is not importable and silently escapes pytest collection — the very
defect the requirement below pins.
"""
from __future__ import annotations

from clams import prompts
from clams.planner import deliverable_scope


def _module_level_strings(module) -> list[str]:
    """Every module-level string constant of ``module``."""
    return [value for value in vars(module).values() if isinstance(value, str)]


def _carries_collectability_requirement(text: str) -> bool:
    """True when ``text`` states both the test-runner discoverability /
    collectability requirement and the hyphenated-filename warning."""
    lowered = text.lower()
    return ("hyphen" in lowered
            and ("discoverable" in lowered or "collectable" in lowered))


# -------------------------------------------------- the guidance constant itself
def test_a_module_level_string_constant_carries_the_requirement():
    """(a) scanning clams.prompts' module-level string constants finds one
    containing both the test-runner discoverability/collectability requirement
    and the hyphenated-filename warning."""
    hits = [text for text in _module_level_strings(prompts)
            if _carries_collectability_requirement(text)]
    assert hits, ("no module-level string constant of clams.prompts carries "
                  "both the collectability requirement and the "
                  "hyphenated-filename warning")


def test_collectability_requirement_names_the_defect_and_the_fix():
    """The requirement constant states both halves: underscore-separated
    importable module names (the fix) and hyphenated filenames breaking
    pytest collection (the defect), phrased as a before-landing confirmation
    consistent with the other task-prompt requirement entries."""
    lowered = prompts.TEST_COLLECTABILITY_REQUIREMENT.lower()
    assert _carries_collectability_requirement(
        prompts.TEST_COLLECTABILITY_REQUIREMENT)
    assert "hyphen" in lowered and "pytest" in lowered
    assert "underscore" in lowered and "importable" in lowered
    assert "landing" in lowered
    assert "runnable" in lowered


def test_requirement_is_part_of_the_task_requirements_guidance():
    """It is stored in the merge/deliverable guidance value itself, not
    bolted on as a parallel paragraph: TASK_REQUIREMENTS renders it alongside
    the commit and test requirements."""
    assert prompts.TEST_COLLECTABILITY_REQUIREMENT in prompts.TASK_REQUIREMENTS
    assert prompts.COMMIT_REQUIREMENT in prompts.TASK_REQUIREMENTS
    assert prompts.TEST_REQUIREMENT in prompts.TASK_REQUIREMENTS


# ---------------------------------------------------- deliverable_scope checks
def _task_prompt_carrying_the_requirement(**overrides) -> dict:
    """A task brief whose prompt text carries the new requirement and whose
    declared deliverables are exactly the files this guidance change touches."""
    brief = {
        "objective": ("Extend the deliverable/merge-conflict guidance in "
                      "src/clams/prompts.py: "
                      + prompts.TEST_COLLECTABILITY_REQUIREMENT),
        "acceptance": ("a module-level string constant of clams.prompts "
                       "carries the test-collectability requirement and "
                       "deliverable_scope validation accepts this prompt"),
        "run": ["python -m pytest tests/test_prompt_merge_requirements.py -q"],
        "writable": ["src/clams/prompts.py",
                     "tests/test_prompt_merge_requirements.py"],
        "deliverables": ["src/clams/prompts.py"],
        "test_file": "tests/test_prompt_merge_requirements.py",
        "repo": "o/r",
    }
    brief.update(overrides)
    return brief


def test_deliverable_scope_accepts_task_prompt_carrying_the_requirement():
    """(b) deliverable_scope validation accepts a task prompt carrying the new
    requirement: every required deliverable is covered by the writable globs."""
    brief = _task_prompt_carrying_the_requirement()
    assert prompts.TEST_COLLECTABILITY_REQUIREMENT in brief["objective"]
    verdict = deliverable_scope.check_brief(brief)
    assert verdict.status == deliverable_scope.VALID
    assert verdict.uncovered == []
    assert verdict.reason == ""


def test_deliverable_scope_still_rejects_uncovered_deliverables():
    """Negative control: the acceptance above is a live verdict, not a
    pass-through — the same prompt is rejected once its test-file deliverable
    falls outside every writable glob."""
    verdict = deliverable_scope.check_brief(
        _task_prompt_carrying_the_requirement(writable=["src/clams/prompts.py"]))
    assert verdict.status == deliverable_scope.REJECTED
    assert "tests/test_prompt_merge_requirements.py" in verdict.uncovered
