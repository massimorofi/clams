"""#522: touched files invisible to git fail the gate with an explicit reason.

The #434 attempt-1 recovery discovered that a modified root package.json was
*invisible to git* — an untracked/ignored file the executor touched silently
dropped out of the committed diff the gate evaluated. The gate now verifies
every touched file is tracked and not ignored, and names each offender.
"""
from __future__ import annotations

import subprocess

import pytest

from clams.executor.evidence import EvidenceGate, detect_untracked_or_ignored
from clams.executor.worktree import WorktreeManager


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture()
def repo(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    (tmp_path / "tracked.py").write_text("t = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-m", "init")
    return tmp_path


def test_untracked_or_ignored_detects_untracked_file(repo):
    (repo / "ghost.py").write_text("g = 1\n")
    assert detect_untracked_or_ignored(repo, ["ghost.py"]) == \
        [{"file": "ghost.py", "reason": "untracked"}]


def test_untracked_or_ignored_detects_gitignored_file(repo):
    (repo / ".gitignore").write_text("build/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-m", "ignore build")
    (repo / "build").mkdir()
    (repo / "build" / "out.js").write_text("x\n")
    assert detect_untracked_or_ignored(repo, ["build/out.js"]) == \
        [{"file": "build/out.js", "reason": "ignored"}]


def test_untracked_or_ignored_tracked_files_pass(repo):
    assert detect_untracked_or_ignored(repo, ["tracked.py"]) == []


def test_untracked_or_ignored_gate_fails_naming_the_file(tmp_path):
    """End to end: a brief whose touched file is untracked fails the gate
    with a reason naming the file, instead of the change vanishing."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    _git(tmp_path, "init", "--bare", str(remote))
    _git(tmp_path, "init", "-b", "main", str(seed))
    (seed / "hello.py").write_text("print('hi')\n")
    _git(seed, "add", ".")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-m", "init")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-u", "origin", "main")
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    path, _branch = wt.add("o/r", "t522", 1, "main")
    (path / "mod.py").write_text("x = 1\n")
    _git(path, "add", ".")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-m", "add mod")
    (path / "invisible.py").write_text("y = 2\n")  # touched, never added
    ev = EvidenceGate(wt).run(
        path, {"run": ["true"], "writable": ["*.py"],
               "touched_files": ["mod.py", "invisible.py"]}, "main")
    check = next(c for c in ev["checks"]
                 if c["check"] == "untracked_or_ignored")
    assert not check["ok"]
    assert "invisible.py" in check["detail"]
    assert "invisible.py" in ev["reason"]
    assert ev["passed"] is False
