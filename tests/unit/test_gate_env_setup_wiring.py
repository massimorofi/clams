"""#518 wiring: the merged gate environment setup step runs inside the gate.

``clams.gate_env_setup.setup_gate_environment`` merged runner detection and
dependency install into one pipeline sharing a single package-manager
choice — but nothing in the production path called it, so the merge existed
only as a tested island (the same failure mode the #523 baseline wiring
fixed for ``gate_baseline``). These tests pin the wiring:

  * a task whose own diff touches a dependency manifest gets a
    ``gate_env_setup`` evidence entry carrying the merged plan — detected
    runner, the ONE package-manager choice shared by detection and install,
    and the install-before-gate command order;
  * a task that touches no manifest records nothing: the verdict shape of
    a pure-code task is unchanged (the plan is recorded, never executed —
    executing installs inside the gate would dirty the worktree and collide
    with the gate's own clean_tree check, #501);
  * a static pin keeps the call site from rotting back into dead code.
"""
from __future__ import annotations

import inspect
import json
import os
import subprocess
from pathlib import Path

import pytest

from clams.executor import evidence as evidence_mod
from clams.executor.evidence import EvidenceGate
from clams.executor.worktree import WorktreeManager

# Hermetic git: never depend on an ambient global/system gitconfig, nor on
# git's auto-detected committer identity (there is none in a bare container).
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
    """A committed repo plus the base sha the gate measures the task from."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    return ws, _git("rev-parse", "HEAD", cwd=ws)


def _commit_task(ws: Path, files: dict[str, str]):
    for name, content in files.items():
        p = ws / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "task", cwd=ws)


def _gate(tmp_path):
    return EvidenceGate(WorktreeManager(str(tmp_path / "workroot")))


def _setup_entry(ev):
    entries = [c for c in ev["checks"] if c.get("check") == "gate_env_setup"]
    assert len(entries) == 1, ev["checks"]
    return entries[0]


def test_gate_env_setup_wiring_records_install_plan(repo, tmp_path):
    """A task that adds requirements.txt gets the merged plan recorded as
    gate evidence: the install step for the added manifest and the
    install-before-gate command order."""
    ws, base = repo
    _commit_task(ws, {"requirements.txt": "", "app.py": "x = 1\n"})
    ev = _gate(tmp_path).run(ws, {"run": ["true"], "writable": ["*"],
                                   "forbidden": []}, base_ref=base)
    assert ev["passed"], ev["reason"]
    entry = _setup_entry(ev)
    assert entry["ok"] is True
    assert entry["install_steps"] == [
        {"ecosystem": "python", "manifest": "requirements.txt", "dir": ".",
         "command": "pip install -r requirements.txt"}]
    phases = [c["phase"] for c in entry["commands_log"]]
    assert phases == ["install", "gate"], (
        "the merged step orders installs before the gate command")


def test_gate_env_setup_wiring_absent_without_manifests(repo, tmp_path):
    """A pure-code task records no setup entry: the verdict shape is exactly
    what it was before the wiring, and the gate still passes."""
    ws, base = repo
    _commit_task(ws, {"app.py": "x = 1\n"})
    ev = _gate(tmp_path).run(ws, {"run": ["true"], "writable": ["*"],
                                   "forbidden": []}, base_ref=base)
    assert ev["passed"], ev["reason"]
    assert not [c for c in ev["checks"]
                if c.get("check") == "gate_env_setup"]


def test_gate_env_setup_wiring_single_package_manager_choice(repo, tmp_path):
    """The wiring's point (#518): detection and install resolve the SAME
    package manager from the lockfile — a pnpm repo detects pnpm and plans
    pnpm install, never npm."""
    ws, base = repo
    (ws / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    _git("add", "pnpm-lock.yaml", cwd=ws)
    _git("commit", "-m", "base: pnpm lockfile", cwd=ws)
    base2 = _git("rev-parse", "HEAD", cwd=ws)
    _commit_task(ws, {"package.json": json.dumps(
        {"scripts": {"test": "node -e 'process.exit(0)'"}})})
    ev = _gate(tmp_path).run(ws, {"run": ["true"], "writable": ["*"],
                                   "forbidden": []}, base_ref=base2)
    entry = _setup_entry(ev)
    assert entry["runner"] == "pnpm"
    assert entry["install_steps"][0]["command"] == "pnpm install"
    assert entry["detected"] is True


def test_gate_env_setup_wiring_static_pin():
    """The call site is the wiring: if evidence.py stops calling the merged
    setup step, #518 silently regresses to a tested island (the exact
    failure mode the #523 baseline wiring had before it was fixed)."""
    src = inspect.getsource(evidence_mod)
    assert "setup_gate_environment(" in src, (
        "EvidenceGate.run must call the merged gate environment setup step")
    assert '"check": "gate_env_setup"' in src, (
        "the merged setup plan must be recorded as gate evidence")
