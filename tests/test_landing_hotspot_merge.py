"""Landing-path hotspot auto-resolution: package.json conflicts resolve
deterministically; everything else still surfaces for a human.

The landing merge (``WorktreeManager.merge_to_base``) used to refuse any
conflicted landing outright — the workflow that hand-resolved package.json
alongside improvements_api.py, improvements_ui.py, repo_learnings.py and
actions.py is exactly this path. The hotspot merge driver (``hotspot_merge.py``,
registered through ``.gitattributes`` as ``merge=clams-json``) is now wired in:
when a landing merge conflicts, conflicted paths are classified against the
merge-driver attribute, hotspot files are fed to the deterministic driver
(three index stages in, merged content staged back), and the merge concludes
and pushes when nothing is left unmerged. Non-hotspot conflicts still abort
and raise with git's own CONFLICT lines — the manual path is untouched — and a
hotspot file the driver refuses (bad JSON) falls back to that same manual
path rather than silently dropping content.

These tests drive the real thing: live bare remotes, real ``git merge``
conflicts, the driver invoked as the subprocess git would invoke it.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from clams import contracts
from clams.bus import InMemoryBus
from clams.config import Settings
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import GitError, WorktreeManager
from clams.planner.review import _conflict_files

REPO_ROOT = Path(__file__).resolve().parents[1]

# Hermetic git: never depend on an ambient global/system gitconfig, nor on
# git's auto-detected committer identity (same discipline as
# test_pre_land_conflict_check.py).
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


def _pkg(dependencies: dict) -> str:
    return json.dumps({"name": "o-r", "version": "1.0.0",
                       "dependencies": dependencies},
                      indent=2, sort_keys=True) + "\n"


@pytest.fixture()
def origin(tmp_path):
    """Bare remote + seed clone whose main carries the hotspot setup: the
    repo's real .gitattributes (package.json -> merge=clams-json) and the
    real hotspot_merge.py driver, plus a package.json and a plain source
    file that can be made to conflict independently."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True,
                   capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True,
                   capture_output=True)
    _git("config", "user.email", "t@t", cwd=seed)
    _git("config", "user.name", "t", cwd=seed)
    shutil.copy(REPO_ROOT / ".gitattributes", seed / ".gitattributes")
    shutil.copy(REPO_ROOT / "hotspot_merge.py", seed / "hotspot_merge.py")
    (seed / "package.json").write_text(_pkg({"alpha": "^1.0.0"}))
    (seed / "app.py").write_text("base\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "init", cwd=seed)
    _git("remote", "add", "origin", str(remote), cwd=seed)
    _git("push", "-u", "origin", "main", cwd=seed)
    return remote, seed


def _main_tip(remote):
    return _git("ls-remote", str(remote), "refs/heads/main").split()[0]


def _workflow_with_work(wt):
    """One finished task branch promoted to the workflow's integration ref:
    it bumps alpha and adds beta in package.json, and edits app.py."""
    path, branch = wt.add("o/r", "t1", 1, "main")
    (path / "package.json").write_text(
        _pkg({"alpha": "^1.5.0", "beta": "^2.0.0"}))
    (path / "app.py").write_text("task side\n")
    _git("add", ".", cwd=path)
    _git("commit", "-m", "t1 work", cwd=path)
    _git("branch", "clams/wf/w1", branch, cwd=wt.repo_dir("o/r"))
    return path


def _move_main(seed, *, deps, app=None):
    """Land a new commit on origin/main the way a merged workflow would."""
    (seed / "package.json").write_text(_pkg(deps))
    if app is not None:
        (seed / "app.py").write_text(app)
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "main moves", cwd=seed)
    _git("push", "origin", "main", cwd=seed)


# The union all three sides imply: higher semver wins the alpha collision,
# each side's addition survives, keys sorted.
EXPECTED_DEPS = {"alpha": "^1.5.0", "beta": "^2.0.0", "gamma": "^0.9.0"}


def test_landing_auto_resolves_package_json_and_surfaces_other_conflict(
        origin, tmp_path):
    """A landing merge with a package.json conflict *plus* a non-hotspot
    conflict: the hotspot file is auto-resolved deterministically by the
    driver (recorded as file + strategy), and the non-hotspot file still
    surfaces for manual resolution — the landing refuses and main never
    moves."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt)
    _move_main(seed, deps={"alpha": "^1.2.0", "gamma": "^0.9.0"},
               app="main side\n")
    tip_before = _main_tip(remote)

    report: list[dict] = []
    with pytest.raises(GitError) as exc:
        wt.merge_to_base("o/r", "clams/wf/w1", "main", auto_resolved=report)

    # the non-hotspot conflict still surfaces for manual resolution,
    # carrying git's own CONFLICT lines the planner's path parses
    assert "CONFLICT" in str(exc.value)
    assert "app.py" in _conflict_files(str(exc.value))
    # package.json was auto-resolved by the hotspot driver and recorded
    # with its strategy name
    assert [(r["file"], r["strategy"]) for r in report] == \
        [("package.json", "clams-json")]
    resolved = report[0]["content"]
    # deterministic merged content: no conflict markers, sorted dependency
    # keys, the higher semver kept on the colliding key
    for marker in ("<<<<<<<", "=======", ">>>>>>>"):
        assert marker not in resolved
    doc = json.loads(resolved)
    deps = doc["dependencies"]
    assert list(deps) == sorted(deps)
    assert deps == EXPECTED_DEPS
    # the unresolved non-hotspot conflict still refuses the landing
    assert _main_tip(remote) == tip_before


def test_landing_auto_resolves_hotspot_only_conflict_and_lands(origin,
                                                              tmp_path):
    """When the only conflict is the hotspot file, the landing completes: the
    driver-resolved package.json (no markers, sorted keys, higher semver)
    is what lands on main, the record names file + strategy, and the
    non-conflicting task work comes along."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt)
    _move_main(seed, deps={"alpha": "^1.2.0", "gamma": "^0.9.0"})

    report: list[dict] = []
    sha = wt.merge_to_base("o/r", "clams/wf/w1", "main",
                           auto_resolved=report)
    assert sha and _main_tip(remote) == sha
    clone = wt.repo_dir("o/r")
    landed = _git("show", f"{sha}:package.json", cwd=clone)
    for marker in ("<<<<<<<", "=======", ">>>>>>>"):
        assert marker not in landed
    doc = json.loads(landed)
    deps = doc["dependencies"]
    assert list(deps) == sorted(deps)
    assert deps == EXPECTED_DEPS
    # byte-stable serialization: exactly what the driver's sorted-key
    # format produces for the union — deterministic, not side-preference
    # (_git strips the blob's trailing newline, so compare without it)
    assert landed + "\n" == json.dumps(
        {"name": "o-r", "version": "1.0.0", "dependencies": EXPECTED_DEPS},
        indent=2, sort_keys=True) + "\n"
    assert [(r["file"], r["strategy"]) for r in report] == \
        [("package.json", "clams-json")]
    assert _git("show", f"{sha}:app.py", cwd=clone) == "task side"


def test_unparseable_hotspot_falls_back_to_manual_resolution(origin,
                                                            tmp_path):
    """A hotspot file the driver cannot parse (main's package.json is not
    valid JSON) falls back to the existing manual-conflict behavior: the
    landing aborts, the file is still reported as conflicted, and nothing
    was auto-resolved or dropped."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt)
    (seed / "package.json").write_text("{ not json\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "main: corrupt manifest", cwd=seed)
    _git("push", "origin", "main", cwd=seed)
    tip_before = _main_tip(remote)

    report: list[dict] = []
    with pytest.raises(GitError) as exc:
        wt.merge_to_base("o/r", "clams/wf/w1", "main", auto_resolved=report)
    assert "CONFLICT" in str(exc.value)
    assert "package.json" in _conflict_files(str(exc.value))
    assert report == []
    assert _main_tip(remote) == tip_before


def test_non_hotspot_conflict_still_refuses_before_any_merge(origin,
                                                            tmp_path):
    """The untouched legacy path: a landing whose only conflict is a plain
    file is still refused by the pre-land dry run before any worktree is
    created — 'exactly as before' means the hotspot wiring must not change
    it."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    path, branch = wt.add("o/r", "t1", 1, "main")
    (path / "app.py").write_text("task side\n")
    _git("add", ".", cwd=path)
    _git("commit", "-m", "t1 work", cwd=path)
    _git("branch", "clams/wf/w1", branch, cwd=wt.repo_dir("o/r"))
    _move_main(seed, deps={"alpha": "^1.0.0"}, app="main side\n")
    tip_before = _main_tip(remote)

    with pytest.raises(GitError) as exc:
        wt.merge_to_base("o/r", "clams/wf/w1", "main")
    assert "pre-land check" in str(exc.value)
    assert _conflict_files(str(exc.value)) == ["app.py"]
    assert _main_tip(remote) == tip_before
    assert not (tmp_path / "work" / "o-r" / "integrate-base").exists()


# ------------------------------------------------------------------ runner level
# The record the planner actually consumes: a workflow.integrate request in,
# a workflow.integrated event out whose detail names what the driver took.

def _integrated(wt):
    s = Settings(_env_file=None)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_events, s.group_planner)
    runner = ExecutorRunner(s, bus, None, wt)
    msg = contracts.WorkflowIntegrate(workflow_id="w1", repo="o/r",
                                      integration_branch="clams/wf/w1")
    runner._integrate_workflow(msg)
    got = bus.read(s.stream_events, s.group_planner, "p", count=10)
    events = [contracts.parse_message(d.payload) for d in got]
    return [e for e in events if e.type == "workflow.integrated"]


def test_runner_records_auto_resolution_in_landing_result(origin, tmp_path):
    """The landing result the planner logs: a hotspot-only conflicted landing
    succeeds and its workflow.integrated detail records the auto-resolved
    file and strategy next to the pushed sha."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    _workflow_with_work(wt)
    _move_main(seed, deps={"alpha": "^1.2.0", "gamma": "^0.9.0"})

    events = _integrated(wt)
    assert len(events) == 1 and events[0].ok
    # detail leads with the pushed sha (first 10), then the auto-resolve record
    assert _main_tip(remote).startswith(events[0].detail.split(";")[0].strip())
    assert "auto-resolved: package.json (clams-json)" in events[0].detail
