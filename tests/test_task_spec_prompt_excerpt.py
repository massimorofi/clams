"""Prompt-excerpt embedding in the task spec context at dispatch time.

A task whose writable scope targets the composed prompt text
(``src/clams/prompts.py``) hardens a paragraph that already exists there. The
dispatch path must ship the *current* excerpt of that paragraph together with
a replace-in-place instruction, so the executor edits the existing paragraph
instead of appending parallel text. A task that does not touch the file is
unchanged — same brief, byte-identical prompt.

(a) tests/test_task_spec_prompt_excerpt.py::test_prompts_task_spec_gets_excerpt_and_instruction
(b) tests/test_task_spec_prompt_excerpt.py::test_non_prompts_task_spec_is_unchanged
"""
from __future__ import annotations

import json

from clams import contracts, prompts
from clams.bus import InMemoryBus
from clams.config import Settings
from clams.db import repo_outbox, repo_projects, repo_tasks, repo_workflows
from clams.executor.runner import build_prompt
from clams.planner import prompt_excerpt as pe
from clams.planner.dispatch import dispatch_ready

# A distinctive substring of the executor prompt's spec paragraph — the block
# the spec-hardening task below points at.
SPEC_PARAGRAPH_PROBE = "Modify only files allowed by the writable paths"

PROMPTS_OBJECTIVE = (
    "Harden the executor spec paragraph that tells the agent to modify only "
    "files allowed by the writable paths and to commit every deliverable "
    "change")


def _prompts_brief(**kw) -> dict:
    base = dict(objective=PROMPTS_OBJECTIVE,
                acceptance="the existing paragraph is reworded in place",
                run=["pytest -q"], writable=[pe.PROMPTS_PATH], repo="o/r")
    base.update(kw)
    return base


def _other_brief(**kw) -> dict:
    base = dict(objective="Tune the dispatcher retry backoff",
                acceptance="backoff is capped and tested",
                run=["pytest -q"], writable=["src/clams/planner/**"],
                repo="o/r")
    base.update(kw)
    return base


# ------------------------------------------------------------- detection
def test_targets_prompt_text_matches_the_scope_gate():
    assert pe.targets_prompt_text(["src/clams/prompts.py"]) is True
    assert pe.targets_prompt_text(["src/clams/**"]) is True
    assert pe.targets_prompt_text(["src/**"]) is True
    assert pe.targets_prompt_text(["**"]) is True


def test_does_not_target_prompt_text():
    assert pe.targets_prompt_text(["docs/**"]) is False
    assert pe.targets_prompt_text(["src/clams/planner/**"]) is False
    assert pe.targets_prompt_text([]) is False
    # a broad writable glob with the file explicitly forbidden does not
    # target it — same veto the scope gate applies
    assert pe.targets_prompt_text(["src/**"],
                                  ["src/clams/prompts.py"]) is False


# ------------------------------------------------------- (a) prompts task
def test_prompts_task_spec_gets_excerpt_and_instruction(db):
    """(a) a task targeting src/clams/prompts.py receives the current
    excerpt and the replace-in-place instruction in its spec context."""
    block = pe.prompt_excerpt_block(db, _prompts_brief())
    assert block
    # the replace-in-place instruction rides with the excerpt
    assert pe.REPLACE_IN_PLACE_INSTRUCTION in block
    # the excerpt is the CURRENT text of the paragraph the task points at
    assert SPEC_PARAGRAPH_PROBE in block
    excerpt = block.split("\n\n")[1]
    assert excerpt in prompts.effective_template(db, "executor_task")
    # the heading names the file so the agent knows what the excerpt is
    assert pe.PROMPTS_PATH in block


def test_excerpt_follows_operator_override(db):
    """The excerpt is the current effective text, not the built-in default."""
    overridden = ("Harden the executor spec: every deliverable change must "
                  "be committed. {objective} {acceptance} "
                  "{prior_failure_block}{writable} {forbidden_line}{run} "
                  "{max_turns} {answer_block}")
    prompts.set_override(db, "executor_task", overridden)
    block = pe.prompt_excerpt_block(
        db, _prompts_brief(
            objective="Harden the executor spec line: every deliverable "
                      "change must be committed before the run ends"))
    assert overridden in block
    assert SPEC_PARAGRAPH_PROBE not in block


def test_relevance_picks_the_plan_prompt_paragraph(db):
    """The excerpt tracks the paragraph the task text actually points at."""
    brief = _prompts_brief(
        objective="In the planning prompt, require each task to give one "
                  "focused deliverable and split oversized work into "
                  "separate tasks",
        acceptance="the planning guidance paragraph is reworded in place")
    block = pe.prompt_excerpt_block(db, brief)
    assert "one focused deliverable" in block
    assert pe.REPLACE_IN_PLACE_INSTRUCTION in block


# --------------------------------------------------- (b) non-prompts task
def test_non_prompts_task_gets_no_block(db):
    assert pe.prompt_excerpt_block(db, _other_brief()) == ""
    assert pe.prompt_excerpt_block(db, _prompts_brief(
        writable=["src/**"], forbidden=[pe.PROMPTS_PATH])) == ""


def test_non_prompts_task_spec_is_unchanged(db):
    """(b) a task not touching prompts.py is unchanged: no excerpt field,
    and the executor prompt is byte-identical to the pre-feature one."""
    shipped = _dispatch_brief(db, _other_brief())
    assert not shipped.get("prompt_excerpt")
    with_field = contracts.Brief(**shipped)
    without_field = contracts.Brief(**{
        k: v for k, v in shipped.items() if k != "prompt_excerpt"})
    assert build_prompt(with_field) == build_prompt(without_field)
    assert pe.REPLACE_IN_PLACE_INSTRUCTION not in build_prompt(with_field)


# --------------------------------------------------------- dispatch path
def _dispatch_brief(db, brief_dict) -> dict:
    """Run the real dispatch path and return the brief that ships on the wire."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    task_id = repo_tasks.create_task(db, wf, 1, "t1",
                                     brief_dict["objective"],
                                     brief_dict["acceptance"], brief_dict)
    dispatch_ready(db, InMemoryBus(), Settings(_env_file=None))
    row = repo_outbox.claim_due(db)[0]
    msg = json.loads(row["payload"])["msg"]
    assert msg["task_id"] == task_id
    return msg["brief"]


def test_dispatch_embeds_excerpt_for_prompts_task(db):
    """(a) end-to-end: the dispatched spec context carries the current
    excerpt and the replace-in-place instruction, and it reaches the prompt
    the executor builds."""
    shipped = _dispatch_brief(db, _prompts_brief())
    assert shipped.get("prompt_excerpt")
    assert SPEC_PARAGRAPH_PROBE in shipped["prompt_excerpt"]
    assert pe.REPLACE_IN_PLACE_INSTRUCTION in shipped["prompt_excerpt"]
    out = build_prompt(contracts.Brief(**shipped))
    assert SPEC_PARAGRAPH_PROBE in out
    assert pe.REPLACE_IN_PLACE_INSTRUCTION in out
    # injection happens at dispatch time only: the stored brief is untouched
    stored = repo_tasks.by_status(db, "dispatched")[0]
    assert "prompt_excerpt" not in json.loads(stored["brief_json"])


def test_dispatch_leaves_other_task_unchanged(db):
    """(b) end-to-end: a task not touching prompts.py ships no excerpt."""
    shipped = _dispatch_brief(db, _other_brief())
    assert not shipped.get("prompt_excerpt")
    stored = repo_tasks.by_status(db, "dispatched")[0]
    assert "prompt_excerpt" not in json.loads(stored["brief_json"])
