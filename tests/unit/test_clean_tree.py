"""#501: the bytecode-dirt filter lives in the gate's clean_tree check.

The #405 filter was placed in ``WorktreeManager.status_porcelain`` only
because the gate check was out of that task's writable paths; it silently
hid bytecode dirt from EVERY consumer of the shared accessor. The filter now
lives in the gate's ``clean_tree`` check; ``status_porcelain`` keeps raw
semantics.
"""
from __future__ import annotations

import subprocess

import pytest

from clams.executor.evidence import EvidenceGate
from clams.executor.worktree import WorktreeManager


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture()
def wt_repo(tmp_path):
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
    path, _branch = wt.add("o/r", "t501", 1, "main")
    return wt, path


def test_clean_tree_gate_ignores_regenerated_bytecode(wt_repo):
    """The gate's own run-command regenerates __pycache__ after the commit;
    clean_tree (the filter's new home) must still pass the tree."""
    wt, path = wt_repo
    (path / "mod.py").write_text("x = 1\n")
    _git(path, "add", ".")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-m", "add mod")
    ev = EvidenceGate(wt).run(
        path, {"run": ["python3 -m py_compile mod.py"],
               "writable": ["*.py"]}, "main")
    clean = next(c for c in ev["checks"] if c["check"] == "clean_tree")
    assert clean["ok"], clean
    assert ev["passed"], ev["reason"]


def test_clean_tree_real_untracked_file_still_fails(wt_repo):
    wt, path = wt_repo
    (path / "mod.py").write_text("x = 1\n")
    _git(path, "add", ".")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-m", "add mod")
    (path / "forgotten.py").write_text("z = 3\n")
    ev = EvidenceGate(wt).run(path, {"run": ["true"], "writable": ["*.py"]},
                              "main")
    clean = next(c for c in ev["checks"] if c["check"] == "clean_tree")
    assert not clean["ok"]
    assert "forgotten.py" in clean["detail"]
    assert ev["passed"] is False


def test_clean_tree_tracked_modification_still_fails(wt_repo):
    wt, path = wt_repo
    (path / "hello.py").write_text("print('dirty')\n")
    ev = EvidenceGate(wt).run(path, {"run": ["true"], "writable": ["*.py"]},
                              "main")
    clean = next(c for c in ev["checks"] if c["check"] == "clean_tree")
    assert not clean["ok"]
    assert "hello.py" in clean["detail"]
