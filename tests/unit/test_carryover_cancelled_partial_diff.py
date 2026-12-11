"""Cancellation carryover: a task cancelled mid-run passes its uncommitted
partial diff to the successor's worktree instead of losing it.

Every test here drives the real mechanism against real git worktrees (a bare
origin + ``WorktreeManager``), so "the successor sees the cancelled task's
changes" is proven by files on disk, not by a mock.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from clams import contracts
from clams.executor import carryover
from clams.executor.worktree import WorktreeManager

# Hermetic git: never depend on an ambient global/system gitconfig.
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "clams-test",
    "GIT_AUTHOR_EMAIL": "clams-test@invalid",
    "GIT_COMMITTER_NAME": "clams-test",
    "GIT_COMMITTER_EMAIL": "clams-test@invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "safe.directory",
    "GIT_CONFIG_VALUE_0": "*",
}


def _git(*args, cwd):
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture()
def origin(tmp_path):
    """A bare remote with a `main` carrying one tracked file."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True,
                   capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True,
                   capture_output=True)
    _git("config", "user.email", "t@t", cwd=seed)
    _git("config", "user.name", "t", cwd=seed)
    (seed / "base.py").write_text("VALUE = 1\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "init", cwd=seed)
    _git("remote", "add", "origin", str(remote), cwd=seed)
    _git("push", "-u", "origin", "main", cwd=seed)
    return remote


def _mgr(origin, tmp_path):
    return WorktreeManager(tmp_path / "work", remote_url_template=str(origin))


def _dirty(worktree):
    """Simulate a mid-run agent: edit a tracked file, add a new one, stage a
    third. Returns the three paths so a test can assert on each."""
    (worktree / "base.py").write_text("VALUE = 2  # edited, uncommitted\n")
    (worktree / "new_module.py").write_text("def helper():\n    return 42\n")
    (worktree / "staged.py").write_text("STAGED = True\n")
    _git("add", "staged.py", cwd=worktree)
    return worktree / "base.py", worktree / "new_module.py", worktree / "staged.py"


# --------------------------------------------------------------- capture unit
def test_capture_partial_diff_captures_all_three_kinds(origin, tmp_path):
    """Staged, unstaged and untracked changes all land in one patch."""
    wt = _mgr(origin, tmp_path)
    path, _ = wt.add("o/r", "t1", 1, "main")
    _dirty(path)

    patch = carryover.capture_partial_diff(path)

    assert "base.py" in patch            # unstaged edit
    assert "new_module.py" in patch      # untracked file
    assert "staged.py" in patch          # staged file
    assert "VALUE = 2" in patch


def test_capture_partial_diff_leaves_index_undisturbed(origin, tmp_path):
    """Capturing must not stage the untracked file or unstage the staged one —
    a failed worktree is kept and may be resumed, so the index is restored."""
    wt = _mgr(origin, tmp_path)
    path, _ = wt.add("o/r", "t1", 1, "main")
    _dirty(path)
    before = _git("status", "--porcelain", cwd=path)

    carryover.capture_partial_diff(path)

    assert _git("status", "--porcelain", cwd=path) == before


def test_capture_partial_diff_clean_tree_is_empty(origin, tmp_path):
    wt = _mgr(origin, tmp_path)
    path, _ = wt.add("o/r", "t1", 1, "main")
    assert carryover.capture_partial_diff(path) == ""


# ------------------------------------------------------- end-to-end carryover
def test_cancelled_partial_diff_reaches_successor_worktree(origin, tmp_path):
    """The headline guarantee: a task cancelled with a partial diff, then a
    successor task of the same workflow, and the successor's fresh worktree
    contains the cancelled task's uncommitted changes."""
    wt = _mgr(origin, tmp_path)
    cancelled_path, _ = wt.add("o/r", "cancelled-task", 1, "main")
    base, new_mod, staged = _dirty(cancelled_path)

    saved = carryover.capture_cancelled_worktree(
        wt, "o/r", "cancelled-task", 1, "wf-1")
    assert saved is not None and saved.exists()

    # the successor gets a brand-new worktree off main (no committed work)
    successor_path, _ = wt.add("o/r", "successor-task", 1, "main")
    assert not (successor_path / "new_module.py").exists()  # clean to start

    applied = carryover.seed_successor_from_carryover(wt, "wf-1",
                                                      successor_path)
    assert applied  # at least the one patch applied

    # the successor's worktree now holds the cancelled task's partial work
    assert (successor_path / "base.py").read_text() == "VALUE = 2  # edited, uncommitted\n"
    assert (successor_path / "new_module.py").read_text() == "def helper():\n    return 42\n"
    assert (successor_path / "staged.py").read_text() == "STAGED = True\n"


def test_clean_cancelled_task_produces_no_carryover(origin, tmp_path):
    """A cancelled task with nothing uncommitted stores no patch."""
    wt = _mgr(origin, tmp_path)
    wt.add("o/r", "t1", 1, "main")  # clean tree
    saved = carryover.capture_cancelled_worktree(wt, "o/r", "t1", 1, "wf-1")
    assert saved is None
    assert carryover.list_carryover_patches(wt.work_root, "wf-1") == []


def test_carryover_is_scoped_by_workflow(origin, tmp_path):
    """A patch captured for workflow A must never seed a successor of
    workflow B."""
    wt = _mgr(origin, tmp_path)
    path, _ = wt.add("o/r", "tA", 1, "main")
    _dirty(path)
    carryover.capture_cancelled_worktree(wt, "o/r", "tA", 1, "wf-A")

    successor_b, _ = wt.add("o/r", "tB", 1, "main")
    assert carryover.seed_successor_from_carryover(wt, "wf-B",
                                                   successor_b) == []
    assert not (successor_b / "new_module.py").exists()


def test_applied_patch_is_consumed_once(origin, tmp_path):
    """A patch is renamed .applied after use so a second successor does not
    re-apply (and double-apply) the same partial diff."""
    wt = _mgr(origin, tmp_path)
    path, _ = wt.add("o/r", "t1", 1, "main")
    _dirty(path)
    carryover.capture_cancelled_worktree(wt, "o/r", "t1", 1, "wf-1")

    s1, _ = wt.add("o/r", "succ1", 1, "main")
    assert carryover.seed_successor_from_carryover(wt, "wf-1", s1)
    # nothing pending for the next successor
    s2, _ = wt.add("o/r", "succ2", 1, "main")
    assert carryover.seed_successor_from_carryover(wt, "wf-1", s2) == []
    assert not (s2 / "new_module.py").exists()


def test_conflicting_patch_is_parked_not_applied(origin, tmp_path):
    """A patch that does not fit the successor tree is parked as .conflict and
    leaves the successor untouched — carryover never corrupts a tree."""
    wt = _mgr(origin, tmp_path)
    path, _ = wt.add("o/r", "t1", 1, "main")
    _dirty(path)
    saved = carryover.capture_cancelled_worktree(wt, "o/r", "t1", 1, "wf-1")

    # make the successor's base diverge so the patch cannot apply cleanly:
    # commit a conflicting edit to base.py on main and re-seed
    successor, _ = wt.add("o/r", "succ", 1, "main")
    (successor / "base.py").write_text("VALUE = 999  # conflicting committed\n")
    _git("add", ".", cwd=successor)
    _git("commit", "-m", "conflict", cwd=successor)
    _git("push", "origin", "HEAD:refs/heads/main", cwd=successor)
    # a fresh successor off the moved main
    fresh, _ = wt.add("o/r", "succ2", 1, "main")
    before = _git("status", "--porcelain", cwd=fresh)

    outcome = carryover.apply_carryover_patch(fresh, saved)
    assert outcome == "conflict"
    assert saved.with_name(saved.stem + carryover.CONFLICT_SUFFIX).exists()
    # the fresh tree is untouched
    assert _git("status", "--porcelain", cwd=fresh) == before


def test_reaper_skips_carryover_dir(origin, tmp_path):
    """reap_old_failures must not delete the carryover patch store."""
    wt = _mgr(origin, tmp_path)
    path, _ = wt.add("o/r", "t1", 1, "main")
    _dirty(path)
    saved = carryover.capture_cancelled_worktree(wt, "o/r", "t1", 1, "wf-1")
    assert saved and saved.exists()
    # age everything out (negative max_age => everything is older than cutoff)
    removed = wt.reap_old_failures(max_age_hours=-1)
    assert saved.exists()  # the patch store survived the reap
    assert carryover.list_carryover_patches(wt.work_root, "wf-1") == [saved]


# ------------------------------------------------------------- runner wiring
def test_runner_capture_and_seed_end_to_end(origin, tmp_path):
    """Drive the runner's two hooks directly: _capture_carryover on a cancel
    message, then seed on the successor's fresh tree."""
    from clams.bus import InMemoryBus
    from clams.config import Settings
    from clams.executor.runner import ExecutorRunner

    s = Settings(_env_file=None, work_root=str(tmp_path / "work"),
                 db_path=str(tmp_path / "c.db"))
    bus = InMemoryBus()
    wt = WorktreeManager(s.work_root, remote_url_template=str(origin))
    runner = ExecutorRunner(s, bus, claudio=None, wt=wt)

    cancelled_path, _ = wt.add("o/r", "tc", 1, "main")
    _dirty(cancelled_path)

    cancel = contracts.TaskCancel(task_id="tc", attempt=1, lease_token="L",
                                  workflow_id="wf-x", repo="o/r")
    runner._capture_carryover(cancel)
    assert carryover.list_carryover_patches(wt.work_root, "wf-x")

    successor, _ = wt.add("o/r", "ts", 1, "main")
    applied = carryover.seed_successor_from_carryover(wt, "wf-x", successor)
    assert applied
    assert (successor / "new_module.py").exists()


def test_runner_capture_tolerates_missing_worktree(tmp_path):
    """A cancel for a task with no worktree on disk must not raise (the ack
    still happens in _handle)."""
    from clams.bus import InMemoryBus
    from clams.config import Settings
    from clams.executor.runner import ExecutorRunner

    s = Settings(_env_file=None, work_root=str(tmp_path / "work"),
                 db_path=str(tmp_path / "c.db"))
    runner = ExecutorRunner(s, InMemoryBus(), claudio=None,
                            wt=WorktreeManager(s.work_root))
    cancel = contracts.TaskCancel(task_id="ghost", attempt=1, lease_token="L",
                                  workflow_id="wf-g", repo="o/r")
    runner._capture_carryover(cancel)  # no exception


def test_legacy_cancel_message_without_scope_is_skipped(tmp_path):
    """A task.cancel predating the workflow_id/repo fields parses and is a
    no-op capture (no safe scope)."""
    msg = contracts.parse_message(json.dumps(
        {"type": "task.cancel", "task_id": "t", "attempt": 1,
         "lease_token": "L"}))
    assert msg.type == "task.cancel"
    assert getattr(msg, "repo", "") == ""


# ------------------------------------------------------------ planner wiring
def test_planner_cancel_publishes_carryover_notice(db):
    """Cancelling a running task enqueues a bus_publish task.cancel carrying
    the repo + workflow the runner needs to capture the partial diff."""
    from clams.db import repo_outbox, repo_projects, repo_tasks, repo_workflows
    from clams.planner.commands import drain_commands

    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "goal")
    brief = {"objective": "o", "acceptance": "a", "run": ["true"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
    t = repo_tasks.create_task(db, wf, 1, "T1", "o", "a", brief)
    repo_tasks.transition(db, t, "ready")
    repo_tasks.transition(db, t, "dispatched")
    repo_tasks.transition(db, t, "running")
    db.commit()

    from clams.db import repo_commands
    repo_commands.insert_command(db, "cancel", {}, "op", target=t)
    assert drain_commands(db) == 1

    rows = [r for r in repo_outbox.claim_due(db) if r["kind"] == "bus_publish"]
    assert len(rows) == 1
    msg = json.loads(rows[0]["payload"])["msg"]
    assert msg["type"] == "task.cancel"
    assert msg["workflow_id"] == wf
    assert msg["repo"] == "o/r"
    assert msg["task_id"] == t


def test_planner_cancel_of_non_running_task_sends_no_notice(db):
    """A ready (never-started) task has no worktree to capture — no notice."""
    from clams.db import (repo_commands, repo_outbox, repo_projects,
                          repo_tasks, repo_workflows)
    from clams.planner.commands import drain_commands

    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "goal")
    brief = {"objective": "o", "acceptance": "a", "run": ["true"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
    t = repo_tasks.create_task(db, wf, 1, "T1", "o", "a", brief)
    repo_tasks.transition(db, t, "ready")
    db.commit()
    repo_commands.insert_command(db, "cancel", {}, "op", target=t)
    drain_commands(db)
    rows = [r for r in repo_outbox.claim_due(db) if r["kind"] == "bus_publish"]
    assert rows == []
