"""The evidence gate runs brief ``run:`` commands in a hermetic environment.

The runner container exports Clams' own wiring (CLAMS_DB_PATH=/data/clams.db,
CLAMS_REDIS_URL, CLAMS_API_HOST, ...), and pydantic-settings reads the process
environment — so a repo test comparing shipped defaults against .env.example
fails on an untouched tree. Live finding: #209/#191/#206 each burned their full
attempt+replan budget on test_env_parity's ``assert './data' == '/data'``
while the agent's own verification stayed green, because the Claudio container
has no CLAMS_* vars. A repo's conftest scrub only helps worktrees cut from a
base that contains it; the gate's own environment is Clams' to own.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from clams.executor.evidence import EvidenceGate
from clams.executor.worktree import WorktreeManager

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
    """A committed checker that exits 1 iff any CLAMS_* var leaked into the
    gate's subprocess env, on top of a base commit."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)
    (ws / "env_check.py").write_text(
        "import os, sys\n"
        "sys.exit(1 if any(k.startswith('CLAMS_') for k in os.environ) else 0)\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "task: env checker", cwd=ws)
    return ws, base_sha


def _brief():
    return {"run": [f'"{sys.executable}" env_check.py'],
            "writable": ["*.py"], "forbidden": []}


def _gate(**wt_kw):
    return EvidenceGate(WorktreeManager("/tmp/unused-in-this-test", **wt_kw))


def test_gate_env_has_no_clams_vars(monkeypatch):
    monkeypatch.setenv("CLAMS_DB_PATH", "/data/clams.db")
    monkeypatch.setenv("CLAMS_REDIS_URL", "redis://x")
    env = _gate()._env()
    assert not [k for k in env if k.startswith("CLAMS_")]
    # the git trust config the gate needs survives the scrub
    assert env["GIT_CONFIG_KEY_0"] == "safe.directory"


def test_git_env_still_applied():
    wt = WorktreeManager("/tmp/unused", git_env={"CLAMS_GIT_HELPER": "x",
                                                 "SOME_TOKEN": "y"})
    env = EvidenceGate(wt)._env()
    # git_env is git plumbing, not repo config: SOME_TOKEN stays; a CLAMS_*
    # entry is scrubbed after the merge so nothing repo-visible leaks through
    assert env["SOME_TOKEN"] == "y"
    assert "CLAMS_GIT_HELPER" not in env


def test_run_command_sees_scrubbed_env(repo, monkeypatch):
    ws, base_sha = repo
    monkeypatch.setenv("CLAMS_DB_PATH", "/data/clams.db")
    # control: the checker really does fail with the ambient (unscrubbed) env,
    # so this test would catch a regression that removed the scrub
    control = subprocess.run(f'"{sys.executable}" env_check.py', shell=True,
                             cwd=str(ws), check=False)
    assert control.returncode == 1

    ev = _gate().run(ws, _brief(), base_ref=base_sha)
    assert ev["passed"] is True, ev["reason"]
