"""Planner placement guidance: whenever a composed task's deliverable modifies
prompt/spec text (``src/clams/prompts.py``), the task spec must carry an
acceptance criterion naming where the new text renders and which existing line
it replaces in place — e.g. replace the 'Commit the intended changes and leave
the worktree clean' line inside the 'Modify only files allowed…' section
rather than appending a new bolt-on section.

The guidance lives as a bullet inside the planner prompt's existing
"For each task:" spec-writing section (the #311/#313 hardening), so every plan
the planner emits pins prompt-text placement up front instead of letting an
edit bolt on a new section. The tests below prove it sits inside that section
via index ordering between the section's anchor lines — not appended after it.
"""
from __future__ import annotations

from clams import prompts
from clams.planner import prompt_excerpt as pe


def _plan_text(db) -> str:
    spec = prompts.PROMPTS["plan"]
    return prompts.render(db, "plan", **spec.sample)


# ------------------------------------------------------- the guidance is present
def test_plan_prompt_default_contains_placement_guidance():
    """The built-in planner prompt constant carries the placement-pinning
    instruction for tasks that edit prompt text."""
    default = prompts.PROMPTS["plan"].default
    assert prompts.PROMPT_PLACEMENT_GUIDANCE in default


def test_rendered_plan_prompt_carries_placement_guidance(db):
    """The guidance reaches the planner through the effective render, not just
    the stored default."""
    assert prompts.PROMPT_PLACEMENT_GUIDANCE in _plan_text(db)


def test_guidance_names_where_text_renders_and_what_it_replaces():
    """The instruction requires the acceptance criterion to state where the
    new text renders and to name the existing line it replaces in place — not
    as a bolt-on section — with the concrete example."""
    guidance = prompts.PROMPT_PLACEMENT_GUIDANCE
    assert "src/clams/prompts.py" in guidance
    assert "acceptance criterion" in guidance
    assert "where the new text renders" in guidance
    assert "which existing line or section it replaces" in guidance
    assert ("replace the 'Commit the intended changes and leave the worktree "
            "clean' line inside the 'Modify only files allowed…' section in "
            "place, not as a bolt-on section") in guidance


# ------------------------------------------------- it sits inside the section
def test_guidance_is_a_bullet_inside_the_for_each_task_section():
    """It renders as one bullet inside the existing "For each task:" list —
    index ordering between the section's anchor lines proves it is inside the
    section, not appended after it. The guidance itself practices the
    placement-pinning it demands."""
    default = prompts.PROMPTS["plan"].default
    bullet = f"- {prompts.PROMPT_PLACEMENT_GUIDANCE}\n"
    assert bullet in default
    assert default.index("For each task:") < default.index(bullet)
    assert default.index(bullet) < default.index(
        "Commands must be non-interactive")


def test_guidance_sits_among_the_spec_writing_bullets():
    """It is integrated next to the other acceptance-criteria bullets — right
    after the text-deliverable bullet it extends — not parked at the end of
    the list."""
    default = prompts.PROMPTS["plan"].default
    bullet = f"- {prompts.PROMPT_PLACEMENT_GUIDANCE}\n"
    assert default.index("When the deliverable is text") < default.index(bullet)
    assert default.index(bullet) < default.index(
        "When the goal names a user-facing surface")


def test_plan_prompt_still_renders_with_its_placeholders():
    """Embedding the guidance did not break the plan template's format
    contract: it validates and trial-renders with its declared placeholders,
    and the guidance survives the render."""
    spec = prompts.PROMPTS["plan"]
    assert prompts.validate("plan", spec.default) is None
    rendered = prompts.render_template(spec.default, "plan", **spec.sample)
    assert prompts.PROMPT_PLACEMENT_GUIDANCE in rendered
    assert "sample goal" in rendered


# ------------------------------------------- the example stays anchored to text
def test_guidance_example_anchors_to_a_real_task_prompt_section():
    """The guidance's example points at the 'Modify only files allowed…'
    section of the executor task prompt and the commit requirement that
    section carries. Both must exist there, in that order, so the example
    cannot drift from the real text it illustrates."""
    executor = prompts.PROMPTS["executor_task"].default
    assert "Modify only files allowed" in executor
    assert prompts.COMMIT_REQUIREMENT in executor
    assert executor.index("Modify only files allowed") < executor.index(
        prompts.COMMIT_REQUIREMENT)


# --------------------------------- coexistence with the prompt-excerpt feature
def test_guidance_does_not_steal_the_spec_paragraph_excerpt(db):
    """The guidance bullet names the 'Modify only files allowed…' section in
    its example, but a task pointing at that section must still get the
    executor spec paragraph as its shipped excerpt: the guidance must not
    hijack the excerpt locator it coexists with."""
    brief = dict(
        objective="Harden the executor spec paragraph that tells the agent "
                  "to modify only files allowed by the writable paths and "
                  "to commit every deliverable change",
        acceptance="the existing paragraph is reworded in place",
        run=["pytest -q"], writable=[pe.PROMPTS_PATH], repo="o/r")
    excerpt = pe.current_prompt_excerpt(db, brief)
    assert "Modify only files allowed by the writable paths" in excerpt
    assert not excerpt.startswith("For each task:")


# --------------------------------------------------- scope: planner prompt only
def test_placement_guidance_is_planner_only(db):
    """The guidance is task-composition advice: it belongs in the plan prompt,
    not in the executor task prompt or the other planner suffixes."""
    for name in ("executor_task", "plan_repair", "plan_replan", "consolidate",
                 "block_suggestion"):
        spec = prompts.PROMPTS[name]
        assert prompts.PROMPT_PLACEMENT_GUIDANCE not in spec.default, name
