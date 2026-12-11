"""Pre-landing merge-tree conflict check: conflicts surface before the merge.

Landing used to discover conflicts the hard way: ``merge_to_base`` created a
temp worktree, ran the real ``git merge``, watched it fail, and aborted —
only then did the conflict travel back to the planner as an event. The live
finding behind the conflict policy (#191/#209) is that this late discovery
strands finished work on the integration refs. ``merge_to_base`` now dry-runs
the landing first with ``git merge-tree --write-tree`` against the freshly
fetched base tip: a conflicted branch raises before any worktree is created
or merge attempted, carrying git's own CONFLICT lines so the existing
question/agent-resolution path parses it unchanged; a clean branch lands
exactly as before. The runner-level tests at the bottom drive the real
wiring — ``ExecutorRunner._integrate_workflow`` against a live git remote —
so "flagged before landing" is proven on the path the planner actually
consumes (a ``workflow.integrated`` event), not only on the worktree call.
"""
from __future__ import annotations

import os
import subprocess

import pytest

from clams import contracts
from clams.bus import InMemoryBus
from clams.config import Settings
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import GitError, WorktreeManager
from clams.planner.review import _conflict_files

# Hermetic git: never depend on an ambient global/system gitconfig, nor on
# git's auto-detected committer identity (same discipline as
# test_worktree_fresh_base.py).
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


def _git(*args, cwd=None):
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args],
                          cwd=str(cwd) if cwd else None, check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture()
def origin(tmp_path):
    """A bare remote with a `main` (hello.txt), plus a seed clone that pushes."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True,
                   capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True,
                   capture_output=True)
    _git("config", "user.email", "t@t", cwd=seed)
    _git("config", "user.name", "t", cwd=seed)
    (seed / "hello.txt").write_text("base\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "init", cwd=seed)
    _git("remote", "add", "origin", str(remote), cwd=seed)
    _git("push", "-u", "origin", "main", cwd=seed)
    return remote, seed


def _main_tip(remote):
    return _git("ls-remote", str(remote), "refs/heads/main").split()[0]


def _workflow_with_work(wt, *, conflict_with_main=False):
    """One finished task branch, promoted to the workflow's integration ref.

    With ``conflict_with_main`` the branch also rewrites hello.txt, which the
    callers then change differently on main.
    """
    path, branch = wt.add("o/r", "t1", 1, "main")
    (path / "work.py").write_text("task work\n")
    _git("add", ".", cwd=path)
    _git("commit", "-m", "t1 work", cwd=path)
    if conflict_with_main:
        (path / "hello.txt").write_text("task side\n")
        _git("add", ".", cwd=path)
        _git("commit", "-m", "t1 touches hello.txt", cwd=path)
    # promote only after every task commit, so the ref carries all the work
    _git("branch", "clams/wf/w1", branch, cwd=wt.repo_dir("o/r"))
    return path


def _move_main(seed, name, content):
    """Land a new commit on origin/main the way a merged workflow would."""
    (seed / name).write_text(content)
    _git("add", ".", cwd=seed)
    _git("commit", "-m", f"main: {name}", cwd=seed)
    _git("push", "origin", "main", cwd=seed)


def test_conflicting_branch_detected_before_landing(origin, tmp_path):
    """A branch that conflicts with the current main tip is caught by the
    dry run, and the landing refuses without touching anything."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt, conflict_with_main=True)
    _move_main(seed, "hello.txt", "main side\n")  # main moves ahead, conflicting
    wt.fetch("o/r")

    conflicts = wt.pre_land_conflicts("o/r", "clams/wf/w1", "main")
    assert conflicts == ["hello.txt"]

    tip_before = _main_tip(remote)
    with pytest.raises(GitError) as exc:
        wt.merge_to_base("o/r", "clams/wf/w1", "main")
    # the failure carries git's own CONFLICT lines, so the planner's existing
    # conflict path (question / agent resolution) parses the files unchanged
    assert "CONFLICT" in str(exc.value)
    assert _conflict_files(str(exc.value)) == ["hello.txt"]
    # nothing landed and nothing was checked out: main is untouched and the
    # temporary integrate-base worktree was never created
    assert _main_tip(remote) == tip_before
    assert not (tmp_path / "work" / "o-r" / "integrate-base").exists()


def test_clean_branch_passes_pre_land_check_and_lands(origin, tmp_path):
    """A branch that does not conflict with the current main tip passes the
    dry run and lands exactly as before."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt)
    _move_main(seed, "other.txt", "unrelated main change\n")
    wt.fetch("o/r")

    assert wt.pre_land_conflicts("o/r", "clams/wf/w1", "main") == []

    sha = wt.merge_to_base("o/r", "clams/wf/w1", "main")
    assert sha
    assert _main_tip(remote) == sha
    clone = wt.repo_dir("o/r")
    assert _git("show", f"{sha}:work.py", cwd=clone) == "task work"
    assert _git("show", f"{sha}:other.txt",
                cwd=clone) == "unrelated main change"


def test_conflict_check_runs_against_current_tip_not_clone_time_base(origin,
                                                                    tmp_path):
    """The dry run compares against the freshly fetched remote tip: a conflict
    introduced on main *after* the clone was made is still detected."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt, conflict_with_main=True)
    # main moves ahead after the clone exists; without a fetch the clone's
    # origin/main ref would not even know about it
    _move_main(seed, "hello.txt", "main side\n")

    wt.fetch("o/r")
    assert wt.pre_land_conflicts("o/r", "clams/wf/w1", "main") == ["hello.txt"]


def test_missing_integration_ref_is_not_reported_as_conflict(origin, tmp_path):
    """An unresolvable ref makes the check inconclusive, not conflicted: the
    empty answer keeps the old fall-through behaviour (the real merge is the
    judge), so merge_to_base fails the way it always did — not as a conflict."""
    remote, _seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    wt.add("o/r", "t1", 1, "main")

    assert wt.pre_land_conflicts("o/r", "clams/wf/ghost", "main") == []
    with pytest.raises(GitError):
        wt.merge_to_base("o/r", "clams/wf/ghost", "main")


def test_no_clone_is_not_reported_as_conflict(tmp_path):
    """Without a clone there is nothing to dry-run against: inconclusive, so
    the caller proceeds exactly as before the check existed."""
    wt = WorktreeManager(tmp_path / "work",
                         remote_url_template=str(tmp_path / "nope.git"))
    assert wt.pre_land_conflicts("o/r", "clams/wf/w1", "main") == []


def _fake_old_git(monkeypatch, *, exit_code=129, stdout="",
                  stderr="error: unknown option `write-tree'"):
    """Make only ``git merge-tree`` fail like a git too old for
    ``--write-tree``; every other git command runs for real."""
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and "merge-tree" in cmd:
            return subprocess.CompletedProcess(list(cmd), exit_code,
                                               stdout, stderr)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("clams.executor.worktree.subprocess.run", fake_run)


def test_old_git_falls_through_to_real_merge(origin, tmp_path, monkeypatch,
                                            caplog):
    """A git too old for ``--write-tree`` (exit neither 0 nor 1) is
    inconclusive, not a conflict: the clean branch still lands via the real
    merge, and the inconclusiveness is logged rather than swallowed."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt)
    _move_main(seed, "other.txt", "unrelated main change\n")
    wt.fetch("o/r")
    _fake_old_git(monkeypatch)

    with caplog.at_level("WARNING", logger="clams.worktree"):
        assert wt.pre_land_conflicts("o/r", "clams/wf/w1", "main") == []
    assert any("inconclusive" in r.getMessage() for r in caplog.records)

    sha = wt.merge_to_base("o/r", "clams/wf/w1", "main")
    assert sha and _main_tip(remote) == sha


def test_old_git_conflict_still_caught_by_real_merge(origin, tmp_path,
                                                    monkeypatch):
    """With the dry run inconclusive the real merge remains the judge: the
    conflict still raises with git's CONFLICT lines, so the check is an
    early warning, never a new hard dependency."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt, conflict_with_main=True)
    _move_main(seed, "hello.txt", "main side\n")
    wt.fetch("o/r")
    _fake_old_git(monkeypatch)

    assert wt.pre_land_conflicts("o/r", "clams/wf/w1", "main") == []
    with pytest.raises(GitError) as exc:
        wt.merge_to_base("o/r", "clams/wf/w1", "main")
    assert "CONFLICT" in str(exc.value)
    assert _conflict_files(str(exc.value)) == ["hello.txt"]


def test_unparsable_conflict_output_is_inconclusive(origin, tmp_path,
                                                   monkeypatch):
    """merge-tree exiting 1 without a parsable path list (tree oid then a
    blank line) is not reported as a conflict: the real merge stays the
    judge, so a clean branch still lands."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt)
    _move_main(seed, "other.txt", "unrelated main change\n")
    wt.fetch("o/r")
    _fake_old_git(monkeypatch, exit_code=1,
                  stdout="8ba4d46376000000000000000000000000000000\n\n",
                  stderr="")

    assert wt.pre_land_conflicts("o/r", "clams/wf/w1", "main") == []
    sha = wt.merge_to_base("o/r", "clams/wf/w1", "main")
    assert sha and _main_tip(remote) == sha


# ------------------------------------------------------------------ runner level
# The wiring the planner actually consumes: a workflow.integrate request in,
# a workflow.integrated event out. These drive ExecutorRunner._integrate_workflow
# against the same live-remote fixtures as the worktree tests, so the early
# flag is proven end to end, not just on the merge_to_base call.

def _runner(wt):
    s = Settings(_env_file=None)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_events, s.group_planner)
    return ExecutorRunner(s, bus, None, wt), bus, s


def _integrated(runner, bus, s):
    msg = contracts.WorkflowIntegrate(workflow_id="w1", repo="o/r",
                                      integration_branch="clams/wf/w1")
    runner._integrate_workflow(msg)
    got = bus.read(s.stream_events, s.group_planner, "p", count=10)
    events = [contracts.parse_message(d.payload) for d in got]
    return [e for e in events if e.type == "workflow.integrated"]


def test_runner_flags_conflicting_workflow_before_landing(origin, tmp_path):
    """A workflow whose integration ref conflicts with the current main tip
    comes back as a failed integration whose detail is the dry run's own
    message — the planner's conflict path parses it into the conflicted
    files, and main never moved."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt, conflict_with_main=True)
    _move_main(seed, "hello.txt", "main side\n")
    tip_before = _main_tip(remote)

    runner, bus, s = _runner(wt)
    events = _integrated(runner, bus, s)

    assert len(events) == 1
    ev = events[0]
    assert ev.workflow_id == "w1" and ev.ok is False
    # flagged by the pre-land dry run, not by a failed real merge: the
    # detail is the check's own message and still carries git's CONFLICT
    # lines, so _conflict_files (question / agent resolution) parses it
    assert "pre-land check" in ev.detail
    assert _conflict_files(ev.detail) == ["hello.txt"]
    # nothing landed: main is exactly where it was before the request
    assert _main_tip(remote) == tip_before


def test_runner_lands_clean_workflow_after_pre_land_check(origin, tmp_path):
    """The mirror case on the wiring path: a clean branch passes the dry run
    and lands — the event reports success and main carries both sides."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt)
    _move_main(seed, "other.txt", "unrelated main change\n")

    runner, bus, s = _runner(wt)
    events = _integrated(runner, bus, s)

    assert len(events) == 1 and events[0].ok
    sha = _main_tip(remote)
    clone = wt.repo_dir("o/r")
    assert _git("show", f"{sha}:work.py", cwd=clone) == "task work"
    assert _git("show", f"{sha}:other.txt",
                cwd=clone) == "unrelated main change"
