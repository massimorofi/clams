"""Toolchain preflight, dependency-cache warming, self-contained watchdog.

Three environment-robustness fixes, one file:

* #315 — the gate preflights the toolchain a brief **declares** before any
  check command runs. A declared binary that is absent and not provisionable
  aborts the gate with an env-class prerequisite error: no run command is
  executed and the attempt ladder is never consumed (a retry of the
  identical command in the identical image fails identically).
* #309 — new worktrees warm a shared dependency cache so gate installs hit
  cache instead of re-downloading the world; idempotent per lockfile hash,
  never dirtying the worktree.
* #330 — the watchdog probe is self-contained: missing or exploding
  external state (dead bus, missing data dir) yields "fail" verdicts, never
  a crashed probe.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from clams.bus import InMemoryBus
from clams.config import Settings
from clams.db.repo_attempts import classify_failure
from clams.executor import provision
from clams.executor import worktree as worktree_mod
from clams.executor.evidence import (ENV_ROOT_CAUSE_PREFIX,
                                     GATE_ENV_ERROR_CODE, EvidenceGate,
                                     gate_error_code)
from clams.executor.provision import (preflight_toolchains,
                                      warm_dependency_cache)
from clams.executor.worktree import WorktreeManager
from clams.planner.watchdog import Watchdog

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

#: a name that cannot exist on any PATH — deterministic "missing tool"
MISSING = "toolchain-xyz-missing"


def _git(*args, cwd):
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    """Base commit + one task commit touching only *.py (gate-ready tree)."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)
    (ws / "mod.py").write_text("x = 1\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "task: add module", cwd=ws)
    return ws, base_sha


def _gate():
    return EvidenceGate(WorktreeManager("/tmp/unused-in-this-test"))


# ----------------------------------------------------------------- #315 unit
def test_preflight_passes_when_declared_tool_available():
    pre = preflight_toolchains({"toolchain": ["sh"]})
    assert pre["ok"] is True
    assert pre["missing"] == [] and pre["provisioned"] == []


def test_preflight_noop_without_declaration():
    pre = preflight_toolchains({"run": ["npm test"]})
    assert pre["ok"] is True and pre["declared"] == []


def test_preflight_provisions_allowlisted_missing_tool(monkeypatch):
    seen = {"calls": []}

    def fake_which(tool):
        # absent until provisioned
        return "/usr/bin/jq" if seen["calls"] else None

    def fake_install(pkgs):
        seen["calls"].append(pkgs)
        return True

    monkeypatch.setattr("shutil.which", fake_which)
    pre = preflight_toolchains({"toolchain": ["jq"]}, install=fake_install)
    assert pre["ok"] is True
    assert pre["provisioned"] == ["jq"]
    assert seen["calls"] == [("jq",)]


def test_preflight_reports_unprovisionable_tool(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda t: None)
    pre = preflight_toolchains({"toolchain": [MISSING]})
    assert pre["ok"] is False
    assert pre["missing"] == [MISSING]
    # actionable: names the tool and says what to do about it
    assert MISSING in pre["root_cause"]
    assert "gate image" in pre["root_cause"]


# ------------------------------------------------------------- #315 via gate
def test_gate_aborts_before_any_run_command_when_toolchain_missing(repo,
                                                                  monkeypatch):
    """The acceptance case: a gate run whose declared tool is missing aborts
    with a prerequisite error *before any attempt is consumed* — no check
    command executes, and the env-class code means the ladder is skipped."""
    ws, base_sha = repo
    executed = []

    def spy_exec(self, cmd, worktree):
        executed.append(cmd)
        return 0, "", ""

    monkeypatch.setattr(EvidenceGate, "_exec", spy_exec)
    brief = {"run": ["npm test"], "toolchain": [MISSING],
             "writable": ["*.py"], "forbidden": []}
    ev = _gate().run(ws, brief, base_ref=base_sha)
    assert ev["passed"] is False
    assert executed == []                       # nothing ran
    assert [c["check"] for c in ev["checks"]] == ["preflight"]
    entry = ev["checks"][0]
    assert entry["missing_tool"] == MISSING and entry["env_failure"] is True
    assert ev["root_cause"].startswith(ENV_ROOT_CAUSE_PREFIX)
    assert MISSING in ev["root_cause"]
    # env-class: the runner blocks the task instead of consuming the ladder
    assert gate_error_code(ev) == GATE_ENV_ERROR_CODE
    assert classify_failure("failed", False, gate_error_code(ev)) == "config"
    # and the rejection is structured, not just prose
    assert ev["rejections"][0]["criterion"] == "preflight"
    assert MISSING in ev["rejections"][0]["observed"]


def test_gate_undeclared_missing_tool_fails_fast_without_ladder(repo):
    """An undeclared tool a run command needs: the reactive exit-127 path
    still tags it env-class, so the attempt ladder is not consumed either."""
    ws, base_sha = repo
    brief = {"run": [f"{MISSING} --version"],
             "writable": ["*.py"], "forbidden": []}
    ev = _gate().run(ws, brief, base_ref=base_sha)
    assert ev["passed"] is False
    assert gate_error_code(ev) == GATE_ENV_ERROR_CODE
    assert classify_failure("failed", False, gate_error_code(ev)) == "config"
    assert MISSING in ev["root_cause"]


def test_gate_runs_after_preflight_provisions_tool(repo, monkeypatch):
    """Declared tool absent but provisionable: preflight installs it and the
    gate proceeds normally — the task is not punished for the env gap."""
    ws, base_sha = repo
    state = {"installed": False}

    def fake_which(tool):
        return f"/usr/bin/{tool}" if state["installed"] else None

    def fake_install(pkgs):
        state["installed"] = True
        return True

    monkeypatch.setattr("shutil.which", fake_which)
    monkeypatch.setattr(provision, "apt_install", fake_install)
    monkeypatch.setattr(EvidenceGate, "_exec",
                        lambda self, cmd, wt: (0, "ok\n", ""))
    brief = {"run": ["npm test"], "toolchain": ["npm"],
             "writable": ["*.py"], "forbidden": []}
    ev = _gate().run(ws, brief, base_ref=base_sha)
    assert ev["passed"] is True
    assert state["installed"] is True
    pre = next(c for c in ev["checks"] if c["check"] == "preflight")
    assert pre["ok"] is True and pre["provisioned"] == "npm"


# ------------------------------------------------------------------ #309 warm
@pytest.fixture()
def wt_repo(tmp_path):
    """A git worktree-ish dir (git repo) to warm."""
    ws = tmp_path / "wt"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    return ws


def test_warm_dependency_cache_noop_without_manifests(wt_repo, tmp_path):
    calls = []
    out = warm_dependency_cache(wt_repo, cache_dir=tmp_path / "c",
                                run_fn=lambda cmd, cwd: calls.append(cmd) or True)
    assert out == [] and calls == []


def test_warm_dependency_cache_npm_shared_cache_and_idempotent(wt_repo,
                                                              tmp_path):
    (wt_repo / ".gitignore").write_text("node_modules\n")
    _git("add", ".", cwd=wt_repo)
    _git("config", "user.email", "t@t", cwd=wt_repo)
    _git("config", "user.name", "t", cwd=wt_repo)
    _git("commit", "-m", "ignore", cwd=wt_repo)
    (wt_repo / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
    cache = tmp_path / "c"
    calls = []

    def run(cmd, cwd):
        calls.append((cmd, cwd))
        return True

    out = warm_dependency_cache(wt_repo, cache_dir=cache, run_fn=run)
    assert len(out) == 1 and out[0]["ok"] is True
    cmd = calls[0][0]
    assert cmd[0] == "npm" and "--prefer-offline" in cmd
    assert str(cache / "npm") in cmd            # shared cache, not per-tree
    # idempotent: same lockfile -> no second download
    out2 = warm_dependency_cache(wt_repo, cache_dir=cache, run_fn=run)
    assert len(calls) == 1
    assert "already warmed" in out2[0]["skipped"]
    # changed lockfile -> re-warm
    (wt_repo / "package-lock.json").write_text('{"lockfileVersion": 3, "x": 1}\n')
    warm_dependency_cache(wt_repo, cache_dir=cache, run_fn=run)
    assert len(calls) == 2


def test_warm_dependency_cache_skips_npm_when_node_modules_not_ignored(wt_repo,
                                                                       tmp_path):
    """Warming npm writes node_modules; untracked build output would fail the
    gate's clean-tree check, so without a gitignore the warm is skipped."""
    (wt_repo / "package-lock.json").write_text("{}\n")
    calls = []
    out = warm_dependency_cache(wt_repo, cache_dir=tmp_path / "c",
                                run_fn=lambda cmd, cwd: calls.append(cmd) or True)
    assert calls == []
    assert out[0]["skipped"] and "gitignore" in out[0]["skipped"].lower()


def test_warm_dependency_cache_pip_downloads_into_cache_not_tree(wt_repo,
                                                                tmp_path):
    (wt_repo / "requirements.txt").write_text("httpx\n")
    cache = tmp_path / "c"
    calls = []
    out = warm_dependency_cache(wt_repo, cache_dir=cache,
                                run_fn=lambda cmd, cwd: calls.append(cmd) or True)
    assert out[0]["manager"] == "pip" and out[0]["ok"] is True
    cmd = calls[0]
    assert cmd[:3] == ["python3", "-m", "pip"] and "download" in cmd
    assert str(cache / "pip") in cmd
    # the worktree itself is untouched — nothing the gate could trip over
    assert sorted(p.name for p in wt_repo.iterdir() if p.name != ".git") == \
        ["requirements.txt"]


def test_warm_dependency_cache_failed_warm_retries_next_time(wt_repo, tmp_path):
    (wt_repo / "requirements.txt").write_text("httpx\n")
    cache = tmp_path / "c"
    results = iter([False, True])
    out = warm_dependency_cache(wt_repo, cache_dir=cache,
                                run_fn=lambda cmd, cwd: next(results))
    assert out[0]["ok"] is False
    out2 = warm_dependency_cache(wt_repo, cache_dir=cache,
                                 run_fn=lambda cmd, cwd: next(results))
    assert out2[0]["ok"] is True                # no marker written on failure


def test_warm_dependency_cache_kill_switch(wt_repo, tmp_path, monkeypatch):
    (wt_repo / "requirements.txt").write_text("httpx\n")
    monkeypatch.setenv("CLAMS_DEP_CACHE_WARM", "0")
    assert warm_dependency_cache(wt_repo, cache_dir=tmp_path / "c",
                                 run_fn=lambda cmd, cwd: True) == []


def test_worktree_add_warms_cache_on_create_only(tmp_path, monkeypatch):
    """#309 wiring: a freshly created worktree gets one warm; a reused
    per_workflow tree does not pay it again."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True,
                   capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True,
                   capture_output=True)
    _git("config", "user.email", "t@t", cwd=seed)
    _git("config", "user.name", "t", cwd=seed)
    (seed / "package-lock.json").write_text("{}\n")
    (seed / ".gitignore").write_text("node_modules\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "seed", cwd=seed)
    _git("remote", "add", "origin", str(remote), cwd=seed)
    _git("push", "origin", "main", cwd=seed)

    warmed = []
    monkeypatch.setattr(worktree_mod, "warm_dependency_cache",
                        lambda path: warmed.append(path) or [])
    wt = WorktreeManager(tmp_path / "work",
                         remote_url_template=str(remote))
    path, _ = wt.add("o/r", "t1", 1, "main", name="wf-w1")
    assert warmed == [path]
    path2, _ = wt.add("o/r", "t2", 1, "main", name="wf-w1", reuse=True)
    assert path2 == path
    assert warmed == [path]                     # reuse does not re-warm


# ------------------------------------------------------------------ #330 wd
class ExplodingBus(InMemoryBus):
    """Every external touchpoint raises — the probe must not."""

    def ping(self):
        raise ConnectionError("redis down")

    def xlen(self, stream):
        raise ConnectionError("redis down")


class ExplodingHealth:
    def health(self):
        raise ConnectionError("claudio unreachable")


def _wd(tmp_path):
    s = Settings(_env_file=None, watchdog_probe_interval_s=0,
                 model_server_url="", min_free_disk_mb=1)
    return Watchdog(ExplodingBus(), ExplodingHealth(), ExplodingHealth(), s,
                    disk_path=str(tmp_path / "nope" / "deeper"))


def test_watchdog_probe_self_contained_no_external_state(db, tmp_path):
    """The probe runs with no external dependencies: a dead bus, an
    unreachable claudio and a data dir outside this checkout all yield
    verdicts, never an exception."""
    wd = _wd(tmp_path)
    results = wd.probe(db)                      # must not raise
    assert results["redis"] == "fail"
    assert results["claudio_planner"] == "fail"
    assert results["claudio_executor"] == "fail"
    assert results["dlq"] == "fail"             # unreadable != provably empty
    assert results["disk"] == "ok"              # fell back to an existing path
    assert results["model_server"] == "ok"      # disabled probe
    for key in ("executors", "oldest_ready", "outbox", "db_size", "replans"):
        assert key in results


def test_watchdog_probe_disk_target_walks_up_to_existing_path(tmp_path):
    wd = _wd(tmp_path)
    assert wd._disk_target() == str(tmp_path)   # nearest existing ancestor
