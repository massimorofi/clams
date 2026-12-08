"""Applicability-gated Learnings injection during task-prompt composition.

The composed prompt carries only the **validated** (``done``) learnings whose
applicability context matches the task, in one concise relevant block. A
learning that is unverified (``pending``), earned on unrelated code, or has no
applicability context at all is never injected — and a task that is not
patching existing code gets no block even when the store is full.
"""
from __future__ import annotations

import json

from clams import commands, contracts
from clams.bus import InMemoryBus
from clams.config import Settings
from clams.db import (repo_learnings, repo_outbox, repo_projects, repo_tasks,
                      repo_workflows)
from clams.executor.runner import build_prompt
from clams.planner.dispatch import dispatch_ready
from clams.prompt import (RELEVANT_LEARNINGS_HEADING, compose_task_prompt,
                          relevant_learnings_block, render_relevant_block)

DB_LESSON = ("Wrap the sqlite3 connection in a retry: a locked database "
             "raises OperationalError under concurrent writers")
CACHE_LESSON = "Redis connections need an explicit socket timeout."


def _brief(**kw) -> contracts.Brief:
    base = dict(objective="Patch the repo layer", acceptance="tests pass",
                run=["pytest -q"], writable=["src/db/**"], repo="o/r",
                task_kind="patch")
    base.update(kw)
    return contracts.Brief(**base)


def _validated(conn, text=DB_LESSON, applicability=None,
               source=repo_learnings.SOURCE_EXECUTOR):
    """A validated (``done``) learning; defaults to the task's own paths."""
    return repo_learnings.insert_learning(
        conn, source, text, status=repo_learnings.STATUS_DONE,
        applicability=applicability if applicability is not None
        else {"paths": ["src/db/repo.py"]})


def _pending(conn, text=DB_LESSON, applicability=None):
    return repo_learnings.insert_learning(
        conn, repo_learnings.SOURCE_EXECUTOR, text,
        applicability=applicability if applicability is not None
        else {"paths": ["src/db/repo.py"]})


# ------------------------------------------------- (a) applicable validated hit
def test_patch_task_prompt_contains_applicable_validated_learning(db):
    """A patch-existing-code task's composed prompt carries the matching
    validated learning's text, under the relevance heading."""
    _validated(db)
    out = compose_task_prompt(db, _brief())
    assert RELEVANT_LEARNINGS_HEADING in out
    assert DB_LESSON in out
    # the task body is still there, ahead of the injected section
    assert out.index("Objective:") < out.index(RELEVANT_LEARNINGS_HEADING)


def test_matching_validated_learning_reaches_the_agent(db):
    """The dispatch-shipped block is what the executor-side prompt appends."""
    _validated(db)
    block = relevant_learnings_block(db, _brief())
    assert DB_LESSON in block
    assert DB_LESSON in build_prompt(_brief(learnings_block=block))


# ---------------------------------------------- (b) unrelated task: no block
def test_unrelated_patch_task_prompt_has_no_learning_block(db):
    """A validated learning earned on other code is not injected."""
    _validated(db, text=CACHE_LESSON, applicability={"paths": ["src/cache/**"]})
    out = compose_task_prompt(db, _brief())
    assert RELEVANT_LEARNINGS_HEADING not in out
    assert CACHE_LESSON not in out


def test_greenfield_task_prompt_has_no_learning_block(db):
    """A task that does not patch existing code retrieves nothing."""
    _validated(db)
    out = compose_task_prompt(db, _brief(task_kind="greenfield"))
    assert RELEVANT_LEARNINGS_HEADING not in out
    assert DB_LESSON not in out


def test_no_matches_composes_like_a_prompt_without_the_feature(db):
    """Nothing applicable -> the prompt is the plain render, byte-identical."""
    _validated(db, text=CACHE_LESSON, applicability={"paths": ["src/cache/**"]})
    brief = _brief()
    plain = commands.build_task_prompt(db, brief, learnings=[])
    assert compose_task_prompt(db, brief) == plain


# ------------------------------------------- (c) unverified learning excluded
def test_unverified_learning_is_excluded_from_injection(db):
    """A pending learning is never injected, even when its context matches;
    once validated the same learning is."""
    learning_id = _pending(db)
    out = compose_task_prompt(db, _brief())
    assert RELEVANT_LEARNINGS_HEADING not in out
    assert DB_LESSON not in out
    repo_learnings.set_status(db, learning_id, repo_learnings.STATUS_DONE)
    assert DB_LESSON in compose_task_prompt(db, _brief())


def test_learning_without_applicability_context_is_never_injected(db):
    """A validated learning with no recorded context matches no task."""
    repo_learnings.insert_learning(db, repo_learnings.SOURCE_EXECUTOR,
                                   DB_LESSON,
                                   status=repo_learnings.STATUS_DONE)
    out = compose_task_prompt(db, _brief())
    assert RELEVANT_LEARNINGS_HEADING not in out
    assert DB_LESSON not in out


# ------------------------------------------------------------------- concise
def test_relevant_block_is_concise(db):
    """The section is capped so a long history cannot crowd out the task."""
    for i in range(20):
        _validated(db, text=f"lesson {i}")
    block = relevant_learnings_block(db, _brief())
    assert block.startswith(RELEVANT_LEARNINGS_HEADING)
    assert block.count("- lesson ") == commands.LEARNINGS_MAX_ITEMS
    assert len(block) <= commands.LEARNINGS_MAX_CHARS + 200


def test_render_relevant_block_empty_inputs():
    assert render_relevant_block([]) == ""
    assert render_relevant_block(None) == ""
    assert render_relevant_block([{"text": "   "}]) == ""


# ------------------------------------------------- dispatch end-to-end gating
def _dispatch_brief(db, brief_dict):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    task_id = repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief_dict)
    dispatch_ready(db, InMemoryBus(), Settings(_env_file=None))
    row = repo_outbox.claim_due(db)[0]
    msg = json.loads(row["payload"])["msg"]
    assert msg["task_id"] == task_id
    return msg["brief"]


_PATCH_TASK = {"objective": "o", "acceptance": "a", "run": ["pytest -q"],
               "writable": ["src/db/**"], "repo": "o/r", "task_kind": "patch"}


def test_dispatch_ships_only_matching_validated_learnings(db):
    _validated(db)                                              # applies
    _pending(db, text=CACHE_LESSON)                             # matches, pending
    _validated(db, text="Cache lesson",
               applicability={"paths": ["src/cache/**"]})       # validated, unrelated
    shipped = _dispatch_brief(db, dict(_PATCH_TASK))
    block = shipped["learnings_block"]
    assert DB_LESSON in block
    assert CACHE_LESSON not in block
    assert "Cache lesson" not in block
    # and exactly that block is what the executor-side prompt carries
    out = build_prompt(contracts.Brief(**shipped))
    assert DB_LESSON in out
    assert CACHE_LESSON not in out
    assert "Cache lesson" not in out


def test_dispatch_ships_nothing_when_no_learning_matches(db):
    _validated(db, applicability={"paths": ["src/cache/**"]})
    shipped = _dispatch_brief(db, dict(_PATCH_TASK))
    assert not shipped.get("learnings_block")
    assert RELEVANT_LEARNINGS_HEADING not in build_prompt(
        contracts.Brief(**shipped))
