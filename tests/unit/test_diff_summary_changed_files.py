"""Per-task diff summary: a non-empty commit records the files it changed,
classified added / modified / deleted; an empty commit yields an empty list.

The summary lives in the executor's diff code
(``WorktreeManager.diff_summary``) and rides on every gate verdict as
``diff_summary``, measured against the task's own baseline — so a task whose
commit touched files never records an empty or omitted file list, while a
deliberate empty commit (``git commit --allow-empty``) records the emptiness
as the evidence itself.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from clams.executor.evidence import EvidenceGate
from clams.executor.worktree import WorktreeManager, empty_diff_summary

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
def repo(tmp_path):
    """Base commit with three tracked files; the task commit is left to each
    test so it can be non-empty or empty."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    (ws / "keep.py").write_text("x = 1\n")
    (ws / "gone.py").write_text("bye = 1\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    return ws, _git("rev-parse", "HEAD", cwd=ws)


def _commit_nonempty(ws: Path) -> str:
    """One commit that adds new.py, modifies keep.py and deletes gone.py."""
    (ws / "new.py").write_text("n = 1\n")
    (ws / "keep.py").write_text("x = 2\n")
    (ws / "gone.py").unlink()
    _git("add", "-A", cwd=ws)
    _git("commit", "-m", "task: touch three files", cwd=ws)
    return _git("rev-parse", "HEAD", cwd=ws)


def _commit_empty(ws: Path) -> str:
    """One commit that changes nothing."""
    _git("commit", "--allow-empty", "-m", "task: verification only", cwd=ws)
    return _git("rev-parse", "HEAD", cwd=ws)


def _wt() -> WorktreeManager:
    return WorktreeManager("/tmp/unused-in-this-test")


def _gate() -> EvidenceGate:
    return EvidenceGate(_wt())


def _brief():
    return {"run": ["true"], "writable": ["*.py"], "forbidden": []}


# ====================================================== WorktreeManager.diff_summary
def test_non_empty_commit_records_changed_files(repo):
    """Acceptance: a non-empty commit's diff summary contains the changed
    file paths, each under the bucket matching what git did to it."""
    ws, base_sha = repo
    _commit_nonempty(ws)
    summary = _wt().diff_summary(ws, base_sha)
    assert set(summary["changed_files"]) == {"new.py", "keep.py", "gone.py"}
    assert summary["added"] == ["new.py"]
    assert summary["modified"] == ["keep.py"]
    assert summary["deleted"] == ["gone.py"]
    assert summary["file_count"] == 3


def test_empty_commit_yields_empty_list(repo):
    """Acceptance: an empty commit yields an empty list — the emptiness is
    the evidence, not a gap."""
    ws, base_sha = repo
    _commit_empty(ws)
    summary = _wt().diff_summary(ws, base_sha)
    assert summary["changed_files"] == []
    assert summary["added"] == []
    assert summary["modified"] == []
    assert summary["deleted"] == []
    assert summary["file_count"] == 0


def test_no_commit_yields_empty_list(repo):
    """With nothing ahead of the baseline the summary is the empty shape —
    identical to the documented fallback."""
    ws, base_sha = repo
    assert _wt().diff_summary(ws, base_sha) == empty_diff_summary()


# ============================================================ gate verdict wiring
def test_gate_diff_summary_records_paths_for_non_empty_commit(repo):
    ws, base_sha = repo
    _commit_nonempty(ws)
    ev = _gate().run(ws, _brief(), base_ref=base_sha)
    assert ev["passed"] is True
    assert set(ev["diff_summary"]["changed_files"]) == {"new.py", "keep.py",
                                                        "gone.py"}
    assert ev["diff_summary"]["added"] == ["new.py"]
    assert ev["diff_summary"]["modified"] == ["keep.py"]
    assert ev["diff_summary"]["deleted"] == ["gone.py"]


def test_gate_diff_summary_empty_for_empty_commit(repo):
    """An empty commit satisfies the >=1-commit check and its diff summary
    records the empty list — not an omitted one."""
    ws, base_sha = repo
    _commit_empty(ws)
    ev = _gate().run(ws, _brief(), base_ref=base_sha)
    assert ev["passed"] is True
    assert "diff_summary" in ev
    assert ev["diff_summary"]["changed_files"] == []
