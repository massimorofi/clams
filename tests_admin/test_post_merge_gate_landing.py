"""End-to-end regression test: the landing step itself, gated by the suite.

``tests_admin/test_post_merge_gate.py`` unit-tests the gate and the landing
wiring with both seams stubbed. This file drives the **landing step itself**
end-to-end, with no injection at all:

* a real git repository (a bare ``origin`` plus a merged tree cloned from it);
* a real conflict between ``main`` and ``integration``, resolved by the test
  — the simulated conflict resolution whose result is being landed;
* a real ``python -m pytest tests_admin -q`` subprocess — the gate's actual
  :data:`~clams_admin.post_merge_gate.GATE_COMMAND` — run inside the merged
  tree against a probe suite this test plants there, so the gate's verdict
  comes from a genuine failing / passing suite.

Both outcomes are pinned:

* a failing post-merge suite **blocks** landing: ``LandingAborted`` (a
  non-success status) is raised and ``main`` on origin is unchanged;
* a passing post-merge suite **lets landing proceed**: the merge commit
  lands on ``main`` and the returned status is success.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from clams_admin.landing import LandingAborted, LandingResult, land_merged_tree

#: Probe suite planted inside the merged tree's ``tests_admin``: the gate's
#: real subprocess run passes / fails on it, driving the gate verdict.
PASSING_PROBE = "def test_probe_passes():\n    assert True\n"
FAILING_PROBE = (
    "def test_probe_fails():\n"
    '    raise AssertionError("post-merge suite failure planted by the landing e2e test")\n'
)

#: Hermetic git environment: fixed identity, no user/system config leaking in.
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "post-merge-gate-e2e",
    "GIT_AUTHOR_EMAIL": "e2e@example.invalid",
    "GIT_COMMITTER_NAME": "post-merge-gate-e2e",
    "GIT_COMMITTER_EMAIL": "e2e@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run git in *cwd*; raise with full output on failure when *check*."""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=GIT_ENV,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed in {cwd} (exit {proc.returncode}):\n"
            f"{proc.stdout}\n{proc.stderr}"
        )
    return proc


def rev(repo: Path, ref: str) -> str:
    """The sha *ref* points at inside *repo*."""
    return git(repo, "rev-parse", ref).stdout.strip()


@pytest.fixture()
def merged_repo(tmp_path: Path):
    """A real repo whose ``main`` HEAD is a resolved merge of ``integration``.

    Builds the landing scenario: ``origin`` (bare) holds ``main`` at the
    pre-merge tip; the merged tree (the landing checkout) already contains
    the merge commit — the simulated conflict resolution — but has not been
    pushed. Returns ``(tree, origin, main_before)`` where *main_before* is
    the sha ``main`` had on origin before any landing attempt.
    """
    origin = tmp_path / "origin.git"
    origin.mkdir()
    git(origin, "init", "--bare", "-b", "main")

    tree = tmp_path / "merged-tree"
    git(tmp_path, "clone", str(origin), "merged-tree")
    git(tree, "checkout", "-B", "main")

    # base tip on main, pushed to origin
    (tree / "shared.txt").write_text("base\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-m", "base")
    git(tree, "push", "origin", "main")

    # integration rewrites shared.txt ...
    git(tree, "checkout", "-b", "integration")
    (tree / "shared.txt").write_text("integration change\n", encoding="utf-8")
    git(tree, "commit", "-am", "integration: rewrite shared.txt")

    # ... and so does main, so merging integration back conflicts for real.
    # origin/main sits at this base tip: the pre-landing state to be pinned.
    git(tree, "checkout", "main")
    (tree / "shared.txt").write_text("landing change\n", encoding="utf-8")
    git(tree, "commit", "-am", "main: rewrite shared.txt")
    git(tree, "push", "origin", "main")
    main_before = rev(origin, "refs/heads/main")

    conflict = git(tree, "merge", "integration", check=False)
    assert conflict.returncode != 0, "fixture must produce a real merge conflict"
    # simulated conflict resolution: keep both sides, commit the merge result
    (tree / "shared.txt").write_text(
        "landing change\nintegration change\n", encoding="utf-8"
    )
    git(tree, "add", "shared.txt")
    git(tree, "commit", "-m", "merge integration into main (conflict resolved)")

    return tree, origin, main_before


def plant_probe(tree: Path, probe_source: str) -> None:
    """Plant the gate's probe suite in the merged tree's ``tests_admin``."""
    tests_admin = tree / "tests_admin"
    tests_admin.mkdir()
    (tests_admin / "test_probe.py").write_text(probe_source, encoding="utf-8")


def test_failing_post_merge_suite_blocks_landing_and_leaves_main_unchanged(
    merged_repo,
):
    """Real gate run fails -> landing aborts with a non-success status, main untouched."""
    tree, origin, main_before = merged_repo
    plant_probe(tree, FAILING_PROBE)

    with pytest.raises(LandingAborted) as excinfo:
        land_merged_tree(tree)

    err = excinfo.value
    assert err.exit_code != 0  # non-success landing status
    assert err.result.passed is False  # the gate's own verdict: suite failed
    # the failing suite's output is surfaced verbatim in the abort message
    assert "test_probe_fails" in str(err)
    # main was never moved: origin still points at the pre-merge tip
    assert rev(origin, "refs/heads/main") == main_before


def test_passing_post_merge_suite_lets_landing_proceed(merged_repo):
    """Real gate run passes -> the resolved merge lands on main."""
    tree, origin, main_before = merged_repo
    plant_probe(tree, PASSING_PROBE)
    merge_sha = rev(tree, "HEAD")
    assert merge_sha != main_before  # the merge commit is what lands

    result = land_merged_tree(tree)

    assert isinstance(result, LandingResult)
    assert result.landed is True
    assert result.gate.passed is True
    assert result.sha == merge_sha
    # main advanced to the merge commit
    assert rev(origin, "refs/heads/main") == merge_sha
