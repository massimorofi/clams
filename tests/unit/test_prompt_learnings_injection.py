"""Recorded Learnings injection into the orchestrator's task prompt.

A task that patches existing working code gets a labelled learnings section
appended to its prompt; a greenfield task gets nothing, and an empty learnings
store leaves the prompt byte-identical to what it was before the feature.

The dispatch path (what actually reaches an agent) is relevance-gated: only
*validated* (``done``) learnings whose applicability context matches the task
are shipped — a pending lesson or a lesson earned on unrelated code never
rides the dispatch (see tests/unit/test_prompt_relevant_learnings.py).
"""
from __future__ import annotations

import json

from clams import commands, contracts, prompts
from clams.db import repo_learnings, repo_outbox, repo_projects, repo_tasks, \
    repo_workflows
from clams.config import Settings
from clams.bus import InMemoryBus
from clams.executor.runner import build_prompt
from clams.planner.dispatch import dispatch_ready

MINIMAL_DIFF = ("Keep the diff minimal: change only the lines the task needs, "
                "never reformat or rewrite untouched neighbours "
                "(Improvement #3)")

GREENFIELD_TEXT = "Add new modules as new files; never edit unrelated code."


def _brief(**kw) -> contracts.Brief:
    base = dict(objective="Patch the runner", acceptance="tests pass",
                run=["pytest -q"], writable=["src/**"], repo="o/r")
    base.update(kw)
    return contracts.Brief(**base)


def _record(conn, text=MINIMAL_DIFF, source=None):
    return repo_learnings.insert_learning(
        conn, source or repo_learnings.SOURCE_EXECUTOR, text)


# ------------------------------------------------------------------ (a) patch
def test_patch_task_prompt_contains_recorded_learning(db):
    """(a) a patch task with recorded learnings yields a prompt carrying the
    learning text under a clearly labelled section."""
    _record(db)
    out = commands.build_task_prompt(db, _brief(task_kind="patch"))
    assert commands.LEARNINGS_HEADING in out
    assert MINIMAL_DIFF in out
    # the task body is still there, ahead of the injected section
    assert out.index("Objective:") < out.index(commands.LEARNINGS_HEADING)


def test_patch_task_detected_from_existing_target_files(db, tmp_path):
    """No marker needed: a writable target that already exists is a patch."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "runner.py").write_text("print('working code')\n")
    _record(db)
    brief = _brief(writable=["src/runner.py"], workspace=str(tmp_path))
    assert commands.is_patch_task(brief) is True
    out = commands.build_task_prompt(db, brief)
    assert MINIMAL_DIFF in out


def test_patch_task_detected_from_recursive_glob(db, tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    _record(db)
    out = commands.build_task_prompt(db, _brief(workspace=str(tmp_path)))
    assert MINIMAL_DIFF in out


def test_patch_task_injects_only_executor_learnings(db):
    """Planner learnings are not executor lessons."""
    _record(db)
    _record(db, "Planner lesson: split oversized goals.",
            source=repo_learnings.SOURCE_PLANNER)
    out = commands.build_task_prompt(db, _brief(task_kind="patch"))
    assert MINIMAL_DIFF in out
    assert "Planner lesson" not in out


def test_patch_task_prompt_lists_several_learnings(db):
    _record(db, MINIMAL_DIFF)
    _record(db, "Run the task's verification commands before committing.")
    out = commands.build_task_prompt(db, _brief(task_kind="patch"))
    assert "Run the task's verification commands before committing." in out


# -------------------------------------------------------------- (b) greenfield
def test_greenfield_task_prompt_has_no_learnings_section(db):
    """(b) a greenfield/new-file task yields no learnings section at all."""
    _record(db)
    out = commands.build_task_prompt(db, _brief(task_kind="greenfield"))
    assert commands.LEARNINGS_HEADING not in out
    assert MINIMAL_DIFF not in out


def test_new_file_task_with_absent_target_has_no_learnings_section(db, tmp_path):
    """Filesystem detection: nothing exists yet, so nothing is being patched."""
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "src").mkdir()
    _record(db)
    brief = _brief(writable=["src/clams/brand_new.py"], workspace=str(tmp_path))
    assert commands.is_patch_task(brief) is False
    out = commands.build_task_prompt(db, brief)
    assert commands.LEARNINGS_HEADING not in out
    assert MINIMAL_DIFF not in out


def test_greenfield_marker_beats_existing_files(db, tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    _record(db)
    brief = _brief(task_kind="greenfield", workspace=str(tmp_path))
    assert commands.is_patch_task(brief) is False
    assert commands.LEARNINGS_HEADING not in commands.build_task_prompt(db, brief)


# --------------------------------------------------- (c) empty learnings store
def _pre_feature_prompt(conn, brief) -> str:
    """Exactly what build_task_prompt returned before the feature existed."""
    vars_ = {
        "objective": brief.objective,
        "acceptance": brief.acceptance,
        "prior_failure_block": (f"{brief.prior_failure}\n"
                                if brief.prior_failure else ""),
        "writable": ", ".join(brief.writable),
        "forbidden_line": (f"Forbidden paths (never touch): "
                           f"{', '.join(brief.forbidden)}\n"
                           if brief.forbidden else ""),
        "run": "; ".join(brief.run),
        "max_turns": brief.max_turns,
        "answer_block": (f"\nThe human answered your earlier question: "
                         f"{brief.answer}\n" if brief.answer else ""),
    }
    return prompts.render(conn, "executor_task", **vars_)


def test_patch_task_with_empty_store_leaves_prompt_unchanged(db):
    """(c) patch task + empty learnings store -> byte-identical prompt."""
    assert repo_learnings.list_learnings(db) == []
    brief = _brief(task_kind="patch")
    assert commands.build_task_prompt(db, brief) == _pre_feature_prompt(db, brief)
    assert commands.LEARNINGS_HEADING not in commands.build_task_prompt(db, brief)


def test_patch_task_with_empty_store_unchanged_with_all_blocks(db):
    """The unchanged guarantee holds with every other prompt block present."""
    brief = _brief(task_kind="patch", forbidden=["docs/**"], answer="use pytest",
                   prior_failure="gate `pytest -q` exit 1")
    assert commands.build_task_prompt(db, brief) == _pre_feature_prompt(db, brief)


def test_learnings_for_prompt_empty_store_returns_empty_string(db):
    assert commands.learnings_for_prompt(db, _brief(task_kind="patch")) == ""


# ------------------------------------------------------------------- helpers
def test_is_patch_task_marker_vocabulary():
    for kind in ("patch", "Patch", " modification ", "fix", "refactor"):
        assert commands.is_patch_task(_brief(task_kind=kind)) is True
    for kind in ("greenfield", "new_file", "scaffold", "creation"):
        assert commands.is_patch_task(_brief(task_kind=kind)) is False


def test_is_patch_task_without_marker_or_workspace_is_not_a_patch():
    assert commands.is_patch_task(_brief()) is False


def test_is_patch_task_missing_workspace_is_not_a_patch(tmp_path):
    assert commands.is_patch_task(
        _brief(workspace=str(tmp_path / "does-not-exist"))) is False


def test_existing_targets_ignores_absolute_and_empty_patterns(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    assert commands.existing_targets(["/etc/passwd", "", None], tmp_path) == []
    assert commands.existing_targets(["a.py"], tmp_path) == ["a.py"]


def test_render_learnings_block_empty_inputs():
    assert commands.render_learnings_block([]) == ""
    assert commands.render_learnings_block(None) == ""
    assert commands.render_learnings_block([{"text": "   "}]) == ""


def test_render_learnings_block_caps_items():
    learnings = [{"text": f"lesson {i}"} for i in range(20)]
    block = commands.render_learnings_block(learnings)
    assert block.count("- lesson ") == commands.LEARNINGS_MAX_ITEMS
    assert len(block) <= commands.LEARNINGS_MAX_CHARS + 200


def test_retrieve_learnings_survives_missing_table():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    assert commands.retrieve_learnings(conn) == []


# ------------------------------------------------------------------- dispatch
def _dispatch_brief(db, brief_dict):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    task_id = repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief_dict)
    dispatch_ready(db, InMemoryBus(), Settings(_env_file=None))
    row = repo_outbox.claim_due(db)[0]
    msg = json.loads(row["payload"])["msg"]
    assert msg["task_id"] == task_id
    return msg["brief"]


def _record_validated(conn, text=MINIMAL_DIFF, applicability=None,
                      source=None):
    """A validated (``done``) learning whose applicability matches the
    dispatch test task (writable ``src/**``)."""
    return repo_learnings.insert_learning(
        conn, source or repo_learnings.SOURCE_EXECUTOR, text,
        status=repo_learnings.STATUS_DONE,
        applicability=applicability or {"paths": ["src/runner.py"]})


def test_dispatch_ships_learnings_for_patch_task(db):
    _record_validated(db)
    shipped = _dispatch_brief(db, {"objective": "o", "acceptance": "a",
                                   "run": ["echo x"], "writable": ["src/**"],
                                   "repo": "o/r", "task_kind": "patch"})
    assert MINIMAL_DIFF in shipped["learnings_block"]
    # and it reaches the agent through the executor-side builder
    assert MINIMAL_DIFF in build_prompt(contracts.Brief(**shipped))


def test_dispatch_ships_nothing_for_unverified_learning(db):
    """A pending learning has not proven itself: it never rides the dispatch."""
    _record(db)  # pending, applicability would otherwise match
    repo_learnings.record_applicability(
        db, repo_learnings.list_learnings(db)[0]["id"],
        {"paths": ["src/runner.py"]})
    shipped = _dispatch_brief(db, {"objective": "o", "acceptance": "a",
                                   "run": ["echo x"], "writable": ["src/**"],
                                   "repo": "o/r", "task_kind": "patch"})
    assert not shipped.get("learnings_block")
    assert MINIMAL_DIFF not in build_prompt(contracts.Brief(**shipped))


def test_dispatch_ships_nothing_for_unrelated_learning(db):
    """A validated lesson earned on other code does not apply to this task."""
    _record_validated(db, applicability={"paths": ["docs/**"]})
    shipped = _dispatch_brief(db, {"objective": "o", "acceptance": "a",
                                   "run": ["echo x"], "writable": ["src/**"],
                                   "repo": "o/r", "task_kind": "patch"})
    assert not shipped.get("learnings_block")
    assert MINIMAL_DIFF not in build_prompt(contracts.Brief(**shipped))


def test_dispatch_ships_nothing_for_greenfield_task(db):
    _record(db)
    shipped = _dispatch_brief(db, {"objective": "o", "acceptance": "a",
                                   "run": ["echo x"], "writable": ["src/**"],
                                   "repo": "o/r", "task_kind": "greenfield"})
    assert not shipped.get("learnings_block")
    assert commands.LEARNINGS_HEADING not in build_prompt(
        contracts.Brief(**shipped))


def test_dispatch_ships_nothing_with_empty_store(db):
    shipped = _dispatch_brief(db, {"objective": "o", "acceptance": "a",
                                   "run": ["echo x"], "writable": ["src/**"],
                                   "repo": "o/r", "task_kind": "patch"})
    assert not shipped.get("learnings_block")
    # the stored brief is untouched: injection happens at dispatch time only
    stored = repo_tasks.by_status(db, "dispatched")[0]
    assert "learnings_block" not in json.loads(stored["brief_json"])


# ------------------------------------------------------------------- executor
def test_executor_prompt_appends_shipped_learnings_block():
    block = commands.render_learnings_block([{"text": MINIMAL_DIFF}])
    out = build_prompt(_brief(learnings_block=block))
    assert commands.LEARNINGS_HEADING in out
    assert MINIMAL_DIFF in out


def test_executor_prompt_without_block_is_unchanged():
    assert build_prompt(_brief()) == build_prompt(_brief(learnings_block=None))
    assert commands.LEARNINGS_HEADING not in build_prompt(_brief())
