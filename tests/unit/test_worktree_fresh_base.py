"""Worktrees must be cut from the current remote tip, not the clone-time snapshot.

The base clone's checked-out branch is frozen at clone time — ``fetch`` never
fast-forwards a checked-out branch — so every task worktree was seeded from a
months-old ``main`` and fixes already merged to main could never reach a retried
task. Live finding: #209/#191/#206 all blocked on a gate whose fix was already
on main (the env-parity conftest scrub could not reach the worktree). ``add()``
now fetches and fast-forwards the clone's branch before branching a new tree.
"""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from clams.executor.worktree import WorktreeManager

# Hermetic git: never depend on an ambient global/system gitconfig, nor on
# git's auto-detected committer identity.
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
    """A bare remote with a `main`, plus a seed clone that can push to it."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True,
                   capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True,
                   capture_output=True)
    _git("config", "user.email", "t@t", cwd=seed)
    _git("config", "user.name", "t", cwd=seed)
    (seed / "hello.txt").write_text("hi\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "init", cwd=seed)
    _git("remote", "add", "origin", str(remote), cwd=seed)
    _git("push", "-u", "origin", "main", cwd=seed)
    return remote, seed


def _push_fix(seed, name):
    """Land a new commit on origin/main the way a merged workflow would."""
    (seed / name).write_text("fix on main\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", f"fix: {name}", cwd=seed)
    _git("push", "origin", "main", cwd=seed)


def test_new_worktree_seeds_from_current_remote_tip(origin, tmp_path):
    """A commit pushed to main after the clone was made must reach the next
    task's worktree — the stale-clone bug cut every tree from clone-time main."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    wt.add("o/r", "t1", 1, "main")  # triggers the clone at `init`
    _push_fix(seed, "fix.txt")      # main moves ahead of the frozen clone

    path, _ = wt.add("o/r", "t2", 1, "main")
    assert (path / "fix.txt").exists()


def test_retry_seed_from_local_branch_survives_fetch(origin, tmp_path):
    """Attempt N seeds from attempt N-1's local branch (work reuse); a remote
    that moved in the meantime must not redirect that seed to origin."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    p1, b1 = wt.add("o/r", "t1", 1, "main")
    (p1 / "work.py").write_text("attempt 1 work\n")
    _git("add", ".", cwd=p1)
    _git("commit", "-m", "t1 work", cwd=p1)
    _push_fix(seed, "fix.txt")

    p2, _ = wt.add("o/r", "t1", 2, b1)
    assert (p2 / "work.py").exists()


def test_diverged_local_branch_is_not_touched(origin, tmp_path):
    """A local base that is not an ancestor of the remote (diverged) is left
    alone — fast-forward only, never a merge into the clone's checkout."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    wt.add("o/r", "t1", 1, "main")
    clone = wt.repo_dir("o/r")
    (clone / "local-only.txt").write_text("diverged\n")
    _git("add", ".", cwd=clone)
    _git("commit", "-m", "local commit", cwd=clone)
    _push_fix(seed, "fix.txt")

    path, _ = wt.add("o/r", "t2", 1, "main")
    assert (path / "local-only.txt").exists()
    assert not (path / "fix.txt").exists()


def test_fetch_aborts_abandoned_merge_in_clone(origin, tmp_path):
    """An agent that ran `git merge` inside the clone and left it conflicted
    must not freeze the base tip: fetch() aborts the abandoned merge so the
    fast-forward can land again (live finding: #191 resolution agents
    poisoned the clone twice and worktrees silently re-seeded from stale
    main)."""
    remote, _seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    wt.add("o/r", "t1", 1, "main")
    clone = wt.repo_dir("o/r")
    # a branch conflicting with main, merged into the clone's checkout and
    # abandoned mid-conflict — exactly the state a rogue agent leaves behind
    _git("checkout", "-b", "bad", cwd=clone)
    (clone / "hello.txt").write_text("bad side\n")
    _git("add", ".", cwd=clone)
    _git("commit", "-m", "bad", cwd=clone)
    _git("checkout", "main", cwd=clone)
    (clone / "hello.txt").write_text("main side\n")
    _git("commit", "-am", "main moves", cwd=clone)
    subprocess.run(["git", "merge", "bad"], cwd=str(clone), check=False,
                   capture_output=True, text=True,
                   env={**os.environ, **GIT_IDENTITY})
    assert (clone / ".git" / "MERGE_HEAD").exists()

    wt.fetch("o/r")
    assert not (clone / ".git" / "MERGE_HEAD").exists()
    assert (clone / "hello.txt").read_text() == "main side\n"


def test_add_survives_unreachable_remote(origin, tmp_path):
    """Fetch is best-effort: an offline or credential-less remote must not
    block dispatch — seeding falls back to the local refs (old behaviour)."""
    remote, _seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    wt.add("o/r", "t1", 1, "main")
    shutil.rmtree(remote)

    path, _ = wt.add("o/r", "t2", 1, "main")
    assert (path / "hello.txt").exists()
