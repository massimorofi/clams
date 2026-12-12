"""Issue #405: the gate's dirty-worktree check must not fail a worktree whose
only dirt is bytecode the gate's own verification re-runs regenerate.

Root cause: the evidence gate's ``clean_tree`` check reads
``WorktreeManager.status_porcelain`` (``git status --porcelain``). The gate's
run-commands (``python3 -m py_compile``, pytest importing modules, any test
run) write ``__pycache__/`` dirs and ``*.pyc`` files *after* the agent
committed, so a checkout that was clean at commit time was failed for dirt the
gate produced itself. The fix enumerates untracked paths individually
(``--untracked-files=all`` — a collapsed ``?? pkg/`` entry neither hides a new
source file inside ``pkg/`` nor misclassifies a dir holding only bytecode) and
drops untracked ``__pycache__/`` / ``*.pyc`` entries. Genuine dirt — tracked
modifications, real untracked files — still fails.

#501 relocated the filter: ``status_porcelain`` keeps RAW semantics (every
consumer sees the true tree state) and the gate's ``clean_tree`` check applies
``filter_regenerated_dirt`` itself. The ``_dirt`` helper below mirrors the
gate's view — raw porcelain through the filter — and
``test_status_porcelain_keeps_raw_semantics`` pins the accessor half.
"""
from __future__ import annotations

import subprocess

import pytest

from clams.executor.evidence import EvidenceGate
from clams.executor.worktree import (
    WorktreeManager,
    filter_regenerated_dirt,
    is_regenerated_artifact,
)


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture()
def wt_repo(tmp_path):
    """A bare remote + one seeded worktree (same shape as the evidence tests)."""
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
    path, _branch = wt.add("o/r", "t405", 1, "main")
    return wt, path


def _dirt(wt, path):
    """The gate's dirt report as porcelain lines (empty list == clean).

    #501: the bytecode filter lives in the gate's ``clean_tree`` check, so
    the gate's view = raw ``status_porcelain`` through ``filter_regenerated_
    dirt``.
    """
    filtered = filter_regenerated_dirt(wt.status_porcelain(path))
    return [l for l in filtered.splitlines() if l.strip()]


def test_status_porcelain_keeps_raw_semantics(wt_repo):
    """#501: the shared accessor no longer hides bytecode — every consumer
    sees the true tree state; only the gate's clean_tree check filters."""
    wt, path = wt_repo
    _commit(path, "mod.py", "x = 1\n")
    (path / "__pycache__").mkdir()
    (path / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"\x00fake")
    raw = wt.status_porcelain(path)
    assert "__pycache__/mod.cpython-312.pyc" in raw
    # ...while the gate's own view (the filtered dirt report) stays clean
    assert _dirt(wt, path) == []


def _commit(path, name, content):
    target = path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    _git(path, "add", ".")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-m", f"add {name}")


# ------------------------------------------------- required scenario 1: clean
def test_pycache_only_dirt_reports_clean(wt_repo):
    """__pycache__ dirs and stray *.pyc as the only dirt: the tree was clean
    at commit time, so the gate's check reports it clean."""
    wt, path = wt_repo
    _commit(path, "mod.py", "x = 1\n")
    # exactly what the gate's own re-runs leave behind after the commit:
    (path / "__pycache__").mkdir()
    (path / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"\x00fake")
    (path / "pkg" / "__pycache__").mkdir(parents=True)
    (path / "pkg" / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"\x00fake")
    (path / "stale.pyc").write_bytes(b"\x00fake")
    # the dirt really exists — raw git sees it; the gate's check ignores it
    raw = _git(path, "status", "--porcelain", "--untracked-files=all")
    assert "__pycache__" in raw and "stale.pyc" in raw
    assert _dirt(wt, path) == []


def test_gate_verdict_passes_with_pycache_only_dirt(wt_repo):
    """The acceptance case end to end: a gate run-command regenerates
    bytecode after the commit; the verdict must still pass."""
    wt, path = wt_repo
    _commit(path, "mod.py", "x = 1\n")
    ev = EvidenceGate(wt).run(
        path, {"run": ["python3 -m py_compile mod.py"], "writable": ["*.py"]},
        "main")
    assert "__pycache__" in _git(path, "status", "--porcelain")
    clean_tree = next(c for c in ev["checks"] if c["check"] == "clean_tree")
    assert clean_tree["ok"]
    assert ev["passed"], ev["reason"]


# --------------------------------- required scenario 2: untracked source dir
def test_untracked_source_in_collapsed_dir_reports_dirty(wt_repo):
    """A new untracked source file inside a fully-untracked dir stays dirty:
    the collapsed ``?? pkg/`` entry is enumerated down to the file itself."""
    wt, path = wt_repo
    _commit(path, "mod.py", "x = 1\n")
    (path / "pkg").mkdir()
    (path / "pkg" / "new.py").write_text("def f():\n    return 1\n")
    # default porcelain collapses the dir to one opaque entry...
    assert _git(path, "status", "--porcelain").strip() == "?? pkg/"
    # ...the gate's check enumerates the file and reports it dirty
    assert _dirt(wt, path) == ["?? pkg/new.py"]


def test_collapsed_dir_holding_only_bytecode_reports_clean(wt_repo):
    """The misclassification half: a collapsed dir whose only content is
    bytecode must not count as dirt once enumerated."""
    wt, path = wt_repo
    _commit(path, "mod.py", "x = 1\n")
    (path / "gen").mkdir()
    (path / "gen" / "a.pyc").write_bytes(b"\x00fake")
    assert _git(path, "status", "--porcelain").strip() == "?? gen/"
    assert _dirt(wt, path) == []


def test_mixed_untracked_dir_reports_only_the_real_file(wt_repo):
    """Source + bytecode in one untracked dir: the dirt detail names the
    source file only, never the bytecode beside it."""
    wt, path = wt_repo
    _commit(path, "mod.py", "x = 1\n")
    (path / "pkg").mkdir()
    (path / "pkg" / "new.py").write_text("y = 2\n")
    (path / "pkg" / "__pycache__").mkdir()
    (path / "pkg" / "__pycache__" / "new.cpython-312.pyc").write_bytes(b"\x00")
    assert _dirt(wt, path) == ["?? pkg/new.py"]


# ------------------------------------- required scenario 3: tracked dirt
def test_tracked_modification_reports_dirty(wt_repo):
    """A modified tracked source file is real dirt and stays dirty."""
    wt, path = wt_repo
    (path / "hello.py").write_text("print('changed')\n")
    assert _dirt(wt, path) == [" M hello.py"]


def test_tracked_pyc_modification_still_dirty(wt_repo):
    """The ignore covers regeneration, not edits: a *tracked* .pyc the work
    modified is a real change."""
    wt, path = wt_repo
    _commit(path, "data.pyc", "orig\n")
    (path / "data.pyc").write_text("changed\n")
    assert _dirt(wt, path) == [" M data.pyc"]


# ------------------------------------------------------- classifier units
def test_filter_keeps_tracked_statuses():
    porcelain = (" M hello.py\nA  added.py\n?? __pycache__/x.pyc\n"
                 "?? stale.pyc\n?? pkg/new.py\n")
    assert filter_regenerated_dirt(porcelain) == (" M hello.py\nA  added.py\n"
                                                  "?? pkg/new.py")


def test_collapsed_dir_entry_is_never_an_artifact():
    # a dir named *.pyc may hide real files; only its contents can be judged
    assert not is_regenerated_artifact("snap.pyc/")
    assert is_regenerated_artifact("snap.pyc")
    assert is_regenerated_artifact("pkg/__pycache__/x.cpython-312.pyc")
    assert not is_regenerated_artifact("pkg/new.py")
