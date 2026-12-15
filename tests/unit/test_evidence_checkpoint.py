"""The evidence gate measures a task from the workflow checkpoint, not base_ref.

In per_workflow mode every task of a workflow lands in one tree, so diffing task
N against ``base_ref`` charges it for everything its predecessors committed. The
baseline is ``checkpoint_sha`` — the commit the workflow context is consistent
with — and it moves forward only when a gate passes (covered in
tests/integration/test_runner_workflow_session.py).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from clams.executor.evidence import EvidenceGate
from clams.executor.worktree import WorktreeManager

# Hermetic git: never depend on an ambient global/system gitconfig, nor on git's
# auto-detected committer identity (there is none in a bare container, where
# `git commit` would fail while passing on a developer machine).
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "clams-test",
    "GIT_AUTHOR_EMAIL": "clams-test@invalid",
    "GIT_COMMITTER_NAME": "clams-test",
    "GIT_COMMITTER_EMAIL": "clams-test@invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(*args, cwd: Path) -> str:
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture(autouse=True)
def _no_ambient_clams(monkeypatch):
    """`Settings` reads CLAMS_* from the process env; a runner host may set them."""
    for key in [k for k in os.environ if k.startswith("CLAMS_")]:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture()
def repo(tmp_path):
    """A real git repo: base commit -> checkpoint commit -> task commit."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)

    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)

    (ws / "earlier_task.md").write_text("landed by an earlier task\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "earlier task", cwd=ws)
    checkpoint_sha = _git("rev-parse", "HEAD", cwd=ws)

    (ws / "this_task.py").write_text("VALUE = 1\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "this task", cwd=ws)

    return ws, base_sha, checkpoint_sha


def _brief(**over) -> dict:
    brief = {"run": ["echo CHECK_OK"], "writable": ["*.py"], "forbidden": []}
    brief.update(over)
    return brief


def _gate():
    return EvidenceGate(WorktreeManager("/tmp/unused-in-this-test"))


def test_changed_files_measured_from_checkpoint_sha(repo):
    """The diff baseline is checkpoint_sha, so only this task's files count."""
    ws, base_sha, checkpoint_sha = repo
    ev = _gate().run(ws, _brief(), base_ref=base_sha,
                     checkpoint_sha=checkpoint_sha)
    assert ev["passed"] is True
    assert ev["changed_files"] == ["this_task.py"]
    commits = [c for c in ev["checks"] if c["check"] == "commits"][0]
    assert commits["count"] == 1
    assert commits["baseline"] == checkpoint_sha
    assert commits["baseline_kind"] == "checkpoint_sha"


def test_base_ref_baseline_would_charge_earlier_work(repo):
    """Without a checkpoint the old base_ref behaviour is the fallback, and it
    is exactly the failure the checkpoint baseline removes: the earlier task's
    file is charged to this attempt and blows the scope check."""
    ws, base_sha, _ = repo
    ev = _gate().run(ws, _brief(), base_ref=base_sha, checkpoint_sha=None)
    assert ev["passed"] is False
    assert "earlier_task.md" in ev["changed_files"]
    assert "this_task.py" in ev["changed_files"]
    scope = [c for c in ev["checks"] if c["check"] == "scope"][0]
    assert scope["ok"] is False
    commits = [c for c in ev["checks"] if c["check"] == "commits"][0]
    assert commits["count"] == 2
    assert commits["baseline_kind"] == "base_ref"


def test_zero_diff_passes_when_a_decision_event_exists(repo):
    """A verification-only task changes nothing; the decision event is what
    makes that a pass rather than an unsatisfiable '>=1 commit' requirement."""
    ws, base_sha, checkpoint_sha = repo
    # roll the tree back to the checkpoint so the diff against it is empty
    _git("reset", "--hard", checkpoint_sha, cwd=ws)
    ev = _gate().run(ws, _brief(), base_ref=base_sha,
                     checkpoint_sha=checkpoint_sha,
                     decision_event={"kind": "decision",
                                     "detail": "no change required"})
    assert ev["passed"] is True
    commits = [c for c in ev["checks"] if c["check"] == "commits"][0]
    assert commits["count"] == 0
    assert commits["ok"] is True
    assert commits["zero_diff"] is True
    assert commits["decision"] == "no change required"
    assert ev["changed_files"] == []


def test_zero_diff_fails_without_a_decision_event(repo):
    """An empty diff with no decision behind it stays a failure: a session that
    silently did nothing must not be able to pass the gate."""
    ws, base_sha, checkpoint_sha = repo
    _git("reset", "--hard", checkpoint_sha, cwd=ws)
    ev = _gate().run(ws, _brief(), base_ref=base_sha,
                     checkpoint_sha=checkpoint_sha)
    assert ev["passed"] is False
    commits = [c for c in ev["checks"] if c["check"] == "commits"][0]
    assert commits["ok"] is False
    assert commits["detail"] == "no commit on branch"
    assert "zero_diff" not in commits
    assert "commits" in ev["reason"]


def test_failing_run_command_still_fails_on_zero_diff_with_decision(repo):
    """The decision event only excuses the missing commit; it never waives a
    failing verification command."""
    ws, base_sha, checkpoint_sha = repo
    _git("reset", "--hard", checkpoint_sha, cwd=ws)
    ev = _gate().run(ws, _brief(run=["exit 1"]), base_ref=base_sha,
                     checkpoint_sha=checkpoint_sha,
                     decision_event={"kind": "decision", "detail": "n/a"})
    assert ev["passed"] is False
    assert any(c["check"] == "run" and not c["ok"] for c in ev["checks"])


def test_harness_files_in_diff_are_flagged_not_vetoed(repo):
    """#564: a feature diff that reaches gate/harness internals surfaces as
    a harness_scope evidence note. The gate still passes — the harness does
    get fixed sometimes — the point is that the edit is visible and
    reviewable instead of riding along silently with a feature diff."""
    ws, base_sha, checkpoint_sha = repo
    (ws / "taxonomy.py").write_text("TAXONOMY = {}\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "feature also edits the gate", cwd=ws)
    ev = _gate().run(ws, _brief(), base_ref=base_sha,
                     checkpoint_sha=checkpoint_sha)
    assert ev["passed"] is True
    harness = [c for c in ev["checks"] if c["check"] == "harness_scope"]
    assert len(harness) == 1
    assert harness[0]["ok"] is True
    assert harness[0]["flagged"] == ["taxonomy.py"]
    assert "review deliberately" in harness[0]["detail"]


def test_no_harness_scope_check_for_ordinary_diff(repo):
    """Clean feature diffs produce no harness_scope noise."""
    ws, base_sha, checkpoint_sha = repo
    ev = _gate().run(ws, _brief(), base_ref=base_sha,
                     checkpoint_sha=checkpoint_sha)
    assert ev["passed"] is True
    assert not [c for c in ev["checks"] if c["check"] == "harness_scope"]
