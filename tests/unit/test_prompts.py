"""Editable prompt templates: render, validate, patch command, dispatch."""
from __future__ import annotations

import json

from clams import contracts, prompts
from clams.db import repo_commands, repo_projects, repo_tasks, repo_workflows
from clams.executor.runner import build_prompt
from clams.planner.commands import drain_commands


def _brief(**kw) -> contracts.Brief:
    base = dict(objective="o", acceptance="a", run=["echo x"],
                writable=["*.py"], repo="o/r")
    base.update(kw)
    return contracts.Brief(**base)


# ---------------------------------------------------------------- rendering

def test_default_render_matches_builtin(db):
    out = prompts.render(db, "plan", max_tasks=5, repo="o/r",
                         base_ref="main", goal="g")
    assert "1 through 5 tasks" in out and "Repository: o/r" in out
    assert "never more than five" in out
    assert "do not pad the plan" in out
    assert "one or two tasks" in out
    assert "dependency DAG" in out  # ordered array, not a forced chain


def test_plan_prompt_pins_narrow_writable_scope(db):
    """The writable-scope sentence of the "For each task:" paragraph is
    pinned in its hardened form: narrow means the narrowest globs covering
    the deliverable and nothing more, and a whole-tree `**` is named as
    unjustified by mere verification convenience."""
    out = " ".join(prompts.render(db, "plan", max_tasks=5, repo="o/r",
                                  base_ref="main", goal="g").split())
    assert "narrowest globs" in out
    assert "cover the deliverable and nothing more" in out
    assert "never justified merely to make verification easier" in out
    assert "one focused deliverable" in out  # the paragraph's lead requirement


def test_replan_prompt_pins_history_vs_branch_state(db):
    """The history paragraph of the replan suffix is pinned in its hardened
    form: history is evidence of attempts, not of current branch state;
    absent work is re-applied, not assumed present; a landing conflict tasks
    a merge preserving both sides' intent instead of a divergent redo."""
    out = " ".join(prompts.render(db, "plan_replan",
                                  prior="- [failed] t").split())
    assert "records what was attempted, not what the branches currently hold" in out
    assert "re-apply work that is absent rather than assuming it is present" in out
    assert "divergent re-fixes collide when the workflow lands" in out
    assert "preserve both sides' intent" in out
    assert "not redo the conflicted work from scratch" in out


def test_override_used_and_reset(db):
    prompts.set_override(db, "plan", "custom {goal} {max_tasks} {repo} {base_ref}")
    assert prompts.render(db, "plan", max_tasks=1, repo="r",
                          base_ref="b", goal="G") == "custom G 1 r b"
    prompts.set_override(db, "plan", None)
    assert "custom" not in prompts.render(db, "plan", max_tasks=1, repo="r",
                                          base_ref="b", goal="G")


def test_broken_template_falls_back_to_default(db):
    # bypasses validate(): simulates a template that renders badly at run time
    prompts.set_override(db, "plan_repair", "oops {nonexistent}")
    out = prompts.render(db, "plan_repair", error="boom")
    assert "boom" in out and "oops" not in out


# ---------------------------------------------------------------- validation

def test_validate_rejects_unknown_and_missing_placeholders():
    assert prompts.validate("plan", "x {goal} {max_tasks} {repo} {base_ref}") is None
    assert "unknown placeholder" in prompts.validate("plan", "{goal} {oops}")
    assert "missing required" in prompts.validate("plan", "{goal}")
    assert prompts.validate("nope", "x") is not None
    assert prompts.validate("plan", None) is None  # reset always ok


def test_consolidate_prompt_contract_rejects_duplicate_input_and_wrong_schema():
    template = prompts.PROMPTS["consolidate"].default
    assert prompts.validate("consolidate", template) is None
    assert "exactly once" in prompts.validate(
        "consolidate", template + "\n{proposals}")
    incompatible = template.replace('"groups"', '"relationships"')
    assert "JSON response keys" in prompts.validate("consolidate", incompatible)


def test_consolidate_validation_explains_json_brace_escaping():
    template = 'Use {proposals}; return {"ids": []}'
    error = prompts.validate("consolidate", template)

    assert error is not None
    assert "escape literal JSON braces as {{ and }}" in error
    assert "{proposals} as the placeholder" in error


def test_legacy_consolidate_override_falls_back_to_builtin(db, caplog):
    template = prompts.PROMPTS["consolidate"].default
    legacy = template.replace('"groups"', '"relationships"') + "\n{proposals}"
    prompts.set_override(db, "consolidate", legacy)

    rendered = prompts.render(db, "consolidate", proposals="id: 1")

    assert '"groups"' in rendered
    assert "exactly once" in caplog.text


# ---------------------------------------------------------------- command

def test_prompt_patch_command_apply_and_reject(db):
    repo_commands.insert_command(
        db, "prompt_patch",
        {"name": "executor_task", "template": "Do: {objective} {acceptance} "
         "{prior_failure_block}{writable} {forbidden_line} {run} "
         "{max_turns} {answer_block}"},
        "web-ui")
    assert drain_commands(db) == 1
    assert prompts.get_override(db, "executor_task") is not None
    # invalid template -> command rejected, override untouched
    cid = repo_commands.insert_command(
        db, "prompt_patch", {"name": "plan", "template": "{bogus}"}, "web-ui")
    drain_commands(db)
    assert repo_commands.get(db, cid)["status"] == "rejected"
    assert prompts.get_override(db, "plan") is None
    # reset
    repo_commands.insert_command(
        db, "prompt_patch", {"name": "executor_task", "template": ""}, "web-ui")
    drain_commands(db)
    assert prompts.get_override(db, "executor_task") is None


# ---------------------------------------------------------------- executor

def test_build_prompt_default_is_stable():
    b = _brief(forbidden=["docs/**"], answer="use pytest")
    out = build_prompt(b)
    assert "Forbidden paths (never touch): docs/**" in out
    assert "The human answered your earlier question: use pytest" in out


def test_build_prompt_uses_template_from_brief():
    b = _brief(prompt_template="ONLY: {objective} | {max_turns}")
    assert build_prompt(b) == "ONLY: o | 40"


def test_build_prompt_bad_template_falls_back():
    b = _brief(prompt_template="{nope}")
    assert "Objective:\no" in build_prompt(b)


def test_build_prompt_renders_run_one_per_line():
    """Each gate command is executed separately, so the prompt must show one
    numbered command per line, never a '; '-joined line."""
    b = _brief(run=["pytest tests/unit -k prompts", "grep -r x src"])
    out = build_prompt(b)
    assert "1. pytest tests/unit -k prompts\n2. grep -r x src" in out


# ---------------------------------------------------------------- dispatch

def test_dispatch_injects_override(db):
    from clams.bus import InMemoryBus
    from clams.config import Settings
    from clams.db import repo_outbox
    from clams.planner.dispatch import dispatch_ready

    prompts.set_override(db, "executor_task", "T: {objective}")
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
    repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief)
    dispatch_ready(db, InMemoryBus(), Settings(_env_file=None))
    row = repo_outbox.claim_due(db)[0]
    msg = json.loads(row["payload"])["msg"]
    assert msg["brief"]["prompt_template"] == "T: {objective}"
    # stored brief_json stays clean (override applied at dispatch time only)
    task = repo_tasks.get_task(db, msg["task_id"])
    assert "prompt_template" not in json.loads(task["brief_json"])
