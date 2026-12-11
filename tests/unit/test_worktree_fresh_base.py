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
from pathlib import Path

import pytest

from clams import contracts
from clams.bus import InMemoryBus
from clams.claudio_client import ChatResponse
from clams.config import Settings
from clams.executor.evidence import EvidenceGate
from clams.executor.runner import ExecutorRunner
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


# --------------------------------------------------------------------------
# Regression: the seed is the branch's CURRENT HEAD, never a stale local ref.
#
# fetch() fast-forwards only the clone's checked-out branch, and only while
# its working tree lets it. A dirty checkout whose incoming commits touch the
# same files (a rogue agent editing the clone directly — the same poisoning
# class as the abandoned-merge finding) blocks the fast-forward, and a base
# branch the clone does not have checked out is never fast-forwarded at all.
# In both cases ``worktree add ... <base_ref>`` used to branch from the stale
# local ref: commits already on the branch were missing from the worktree,
# invisible to the gate and to every successor. add() now resolves the seed
# to the current branch HEAD (resolve_seed).
# --------------------------------------------------------------------------


def _advance_main_touching_tracked(seed, name="hello.txt", text="fixed upstream\n"):
    """Push a commit that modifies a tracked file — the shape of upstream fix
    that makes ``merge --ff-only`` refuse on a dirty clone checkout."""
    (seed / name).write_text(text)
    _git("add", ".", cwd=seed)
    _git("commit", "-m", f"fix {name}", cwd=seed)
    _git("push", "origin", "main", cwd=seed)


def test_worktree_base_ref_equals_current_branch_head(origin, tmp_path):
    """A dirty clone checkout blocks the fast-forward, freezing the local
    base ref behind origin — the new worktree's base ref must still equal the
    current branch HEAD, not the stale local ref."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    wt.add("o/r", "t1", 1, "main")
    clone = wt.repo_dir("o/r")
    (clone / "hello.txt").write_text("dirty scratch from a rogue agent\n")
    _advance_main_touching_tracked(seed)
    head = _git("rev-parse", "main", cwd=seed)  # == origin/main tip

    # the fast-forward was indeed refused: the clone's local ref stayed stale
    assert _git("rev-parse", "refs/heads/main", cwd=clone) != head

    path, _ = wt.add("o/r", "t2", 1, "main")
    assert wt.head_commit(path) == head
    assert (path / "hello.txt").read_text() == "fixed upstream\n"


def test_stale_local_branch_not_checked_out_resolves_to_head(origin, tmp_path):
    """A base branch whose local ref exists but lags origin — and is not the
    clone's checked-out branch, so fetch's fast-forward never touches it —
    must still seed from the current branch HEAD."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    wt.add("o/r", "t1", 1, "main")
    clone = wt.repo_dir("o/r")
    _git("fetch", "origin", cwd=clone)
    _git("branch", "release", "origin/main", cwd=clone)  # local ref at C0
    _git("checkout", "-b", "release2", cwd=seed)
    (seed / "rel.txt").write_text("release work\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "release work", cwd=seed)
    _git("push", "origin", "release2:release", cwd=seed)
    head = _git("rev-parse", "release2", cwd=seed)  # == origin/release tip

    path, _ = wt.add("o/r", "t2", 1, "release")
    assert wt.head_commit(path) == head
    assert (path / "rel.txt").exists()


def test_committed_file_visible_to_commit_gate(origin, tmp_path):
    """A file committed on the branch is present in the base task's worktree
    and seen by the commit gate: the gate evaluates against the seed HEAD,
    so the upstream commit is neither charged to the task's diff nor credited
    as the task's own commit — only the task's work counts."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    wt.add("o/r", "t1", 1, "main")
    clone = wt.repo_dir("o/r")
    (clone / "hello.txt").write_text("dirty scratch\n")  # blocks the ff
    _advance_main_touching_tracked(seed)

    path, _ = wt.add("o/r", "t2", 1, "main")
    # the file committed on the branch is present in the worktree
    assert (path / "hello.txt").read_text() == "fixed upstream\n"

    # the agent does its work on top of the current HEAD
    (path / "agent.py").write_text("print('work')\n")
    _git("add", ".", cwd=path)
    _git("commit", "-m", "task work", cwd=path)

    seed_head = _git("rev-parse", "main", cwd=seed)
    gate = EvidenceGate(wt)
    # exactly how the runner now calls the gate for a base task: the baseline
    # is the seed HEAD the worktree was branched from, not the stale ref name
    ev = gate.run(path, {"run": ["test -f hello.txt"], "writable": ["*.py"]},
                  seed_head, scope_base=seed_head)
    assert ev["passed"], ev["reason"]
    commits = [c for c in ev["checks"] if c["check"] == "commits"][0]
    assert commits["count"] == 1  # only the task's own commit, not upstream's
    assert ev["changed_files"] == ["agent.py"]
    assert ev["changed_files_vs_base"] == ["agent.py"]


# --------------------------------------------------------------------------
# Regression through the real dispatch path: the RUNNER must hand the commit
# gate the seed HEAD, not the base ref name. The tests above call
# EvidenceGate.run directly; this one drives ExecutorRunner end-to-end (fake
# agent, in-memory bus) so the wiring — worktree seeded from the current
# branch HEAD, gate baseline = that seed HEAD — is covered, not just the
# gate's behaviour when handed the right baseline.
# --------------------------------------------------------------------------


class _FakeAgent:
    """Scripted Claudio: commits one file in the dispatched worktree."""

    def __init__(self, action):
        self.action = action

    def chat(self, message, session_id=None, approval_mode=None,
             workspace_dir=None, timeout=None):
        self.action(Path(workspace_dir))
        return ChatResponse(run_id="r1", session_id=session_id or "s1",
                            final_output="done the work", usage={})


def test_runner_gates_base_task_against_seed_head(origin, tmp_path):
    """A base task dispatched while the clone's local base ref lags the branch
    tip: its worktree is seeded from the current HEAD (the run check sees the
    file committed on the branch), and the commit gate evaluates against that
    seed HEAD — the upstream commit is neither charged to the task's diff nor
    credited as the task's own commit."""
    remote, seed = origin
    s = Settings(_env_file=None, heartbeat_interval_s=1,
                 executor_alive_interval_s=0,
                 work_root=str(tmp_path / "run"), db_path=str(tmp_path / "c.db"))
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    wt.add("o/r", "warm", 1, "main")  # clone exists at the initial commit
    clone = wt.repo_dir("o/r")
    (clone / "hello.txt").write_text("dirty scratch\n")  # blocks the ff

    # upstream fix on main: touches the dirtied tracked file (so the clone's
    # fast-forward is refused and its local ref stays stale) and adds a file
    # the task's gate command depends on
    (seed / "hello.txt").write_text("fixed upstream\n")
    (seed / "fix.txt").write_text("fix on main\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "fix: upstream", cwd=seed)
    _git("push", "origin", "main", cwd=seed)
    seed_head = _git("rev-parse", "main", cwd=seed)
    assert _git("rev-parse", "refs/heads/main", cwd=clone) != seed_head

    # the gate demands both the upstream file (proving the seed carried it)
    # and the task's own deliverable: with only fix.txt the pre-dispatch
    # already-done detector would auto-complete the task on the seeded tree
    # and the commit gate would never run
    brief = contracts.Brief(
        objective="prove the upstream fix is visible",
        acceptance="fix.txt present; task commits its own file",
        run=["test -f fix.txt", "test -f agent.py"],
        writable=["*.py"], repo="o/r", base_ref="main")
    msg = contracts.TaskDispatch(task_id="t2", workflow_id="w1", attempt=1,
                                 lease_token="L1", brief=brief)
    bus.publish(s.stream_tasks, contracts.dump_message(msg))

    def agent(ws: Path):
        (ws / "agent.py").write_text("print('work')\n")
        _git("add", ".", cwd=ws)
        _git("commit", "-m", "task work", cwd=ws)

    runner = ExecutorRunner(s, bus, _FakeAgent(agent), wt)
    got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
    runner._handle(got[0])

    bus.ensure_group(s.stream_events, "testgrp")
    events = [contracts.parse_message(d.payload)
              for d in bus.read(s.stream_events, "testgrp", "t", count=50)]
    res = [e for e in events if e.type == "task.result"][-1]
    assert res.outcome == "success", res.evidence
    ev = res.evidence
    assert ev["passed"] is True, ev["reason"]
    commits = [c for c in ev["checks"] if c["check"] == "commits"][0]
    assert commits["count"] == 1  # the task's own commit only, not upstream's
    assert commits["baseline"] == seed_head  # gate measured from the seed HEAD
    assert ev["changed_files"] == ["agent.py"]
