"""Task-prompt requirements: every composed implementation task prompt carries
two explicit requirements — commit the work, and add and run tests covering
the change.

The requirements render inside the executor task prompt's existing spec
paragraph (the "Modify only files allowed..." section), alongside the
premise-validation (#311) and acceptance-criteria-pinning (#313) hardening of
the task spec — not as a separate bolt-on block. Non-implementation prompts
(the planner's decomposition/repair/replan prompts, the consolidation prompt
and the block-suggestion prompt) must not gain them.
"""
from __future__ import annotations

from clams import commands, contracts, prompts
from clams.executor.runner import build_prompt


def _brief(**kw) -> contracts.Brief:
    base = {"objective": "Patch the runner", "acceptance": "tests pass",
            "run": ["pytest -q"], "writable": ["src/**"], "repo": "o/r"}
    base.update(kw)
    return contracts.Brief(**base)


# ------------------------------------------------- implementation task prompts
def test_composed_task_prompt_has_commit_requirement(db):
    """(1) the composed implementation task prompt states the commit
    requirement explicitly: commit before finishing, no uncommitted
    deliverable changes."""
    out = commands.build_task_prompt(db, _brief())
    assert prompts.COMMIT_REQUIREMENT in out
    assert "commit your work before finishing" in out
    assert "leave no uncommitted deliverable changes in the worktree" in out


def test_composed_task_prompt_has_test_requirement(db):
    """(2) the composed implementation task prompt states the test
    requirement explicitly: add tests covering the change and run them."""
    out = commands.build_task_prompt(db, _brief())
    assert prompts.TEST_REQUIREMENT in out
    assert "add tests covering the change and run them before finishing" in out


def test_requirements_apply_to_patch_and_greenfield_tasks(db):
    """Every implementation task carries them — both task kinds."""
    for kind in ("patch", "greenfield", None):
        out = commands.build_task_prompt(db, _brief(task_kind=kind))
        assert prompts.COMMIT_REQUIREMENT in out
        assert prompts.TEST_REQUIREMENT in out


def test_executor_side_prompt_carries_both_requirements():
    """The executor-side composition (what actually reaches the agent on a
    dispatch) renders the same requirements."""
    out = build_prompt(_brief())
    assert prompts.COMMIT_REQUIREMENT in out
    assert prompts.TEST_REQUIREMENT in out


def test_executor_side_prompt_renders_requirements_in_existing_section():
    """The executor-side composition places the requirements inside the
    existing spec section too — the same framing as the planner-side render,
    not appended after the verification-commands block."""
    out = build_prompt(_brief())
    assert out.index("Modify only files allowed") < out.index(
        prompts.TASK_REQUIREMENTS)
    assert out.index(prompts.TASK_REQUIREMENTS) < out.index(
        "Required verification commands:")


def test_requirements_render_inside_existing_spec_section(db):
    """They are part of the existing composed prompt section, not a separate
    appended block: the requirements sit inside the spec paragraph between
    the writable-paths line and the verification-commands section, and the
    paragraph's surrounding sentences are intact."""
    out = commands.build_task_prompt(db, _brief())
    assert out.index("Writable paths:") < out.index(prompts.TASK_REQUIREMENTS)
    assert out.index(prompts.TASK_REQUIREMENTS) < out.index(
        "Required verification commands:")
    # the rest of the same paragraph still frames them
    assert out.index("Modify only files allowed") < out.index(
        prompts.TASK_REQUIREMENTS)
    assert out.index(prompts.TASK_REQUIREMENTS) < out.index(
        "Do not claim a check passed unless you ran it.")


def test_default_template_is_the_single_source_of_the_requirements():
    """The constants the tests assert on are the text the built-in template
    actually renders (no drift between spec and prompt)."""
    default = prompts.PROMPTS["executor_task"].default
    assert prompts.TASK_REQUIREMENTS in default
    assert prompts.COMMIT_REQUIREMENT in default
    assert prompts.TEST_REQUIREMENT in default


# --------------------------------------------------- non-implementation prompts
def test_non_implementation_prompts_do_not_gain_the_requirements(db):
    """The planner-side prompts (decomposition, repair, replan), the
    improvements consolidation prompt and the block-suggestion prompt are not
    implementation task prompts: they must not gain the commit/test
    requirement sections."""
    for name in ("plan", "plan_repair", "plan_replan", "consolidate",
                 "block_suggestion"):
        spec = prompts.PROMPTS[name]
        text = prompts.render(db, name, **spec.sample)
        assert prompts.COMMIT_REQUIREMENT not in text, name
        assert prompts.TEST_REQUIREMENT not in text, name
        assert "Two requirements apply to every implementation task" not in text


def test_plan_prompt_unchanged_apart_from_executor(db):
    """The plan prompt still renders its own content and gains nothing from
    this feature."""
    spec = prompts.PROMPTS["plan"]
    text = prompts.render(db, "plan", **spec.sample)
    assert "You are Clams' planning agent." in text
    assert "commit your work before finishing" not in text
