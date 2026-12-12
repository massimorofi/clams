"""#530: the frontend test runner is wired into the gate verification path.

The workflow added a native vitest runner (frontend/package.json,
vitest.config.ts) because executors could not verify frontend component
work — coverage that nothing invokes prevents nothing. The gate now appends
the frontend suite whenever a task's diff touches ``frontend/``.
"""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from clams.executor.evidence import EvidenceGate
from clams.executor.worktree import WorktreeManager
from clams.gate_env_setup import (frontend_gate_commands, frontend_test_command,
                                  touches_frontend)

needs_npm = pytest.mark.skipif(shutil.which("npm") is None,
                               reason="npm not installed in this environment")


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True).stdout


def _make_frontend(repo):
    fe = repo / "frontend"
    fe.mkdir(exist_ok=True)
    (fe / "package.json").write_text(json.dumps(
        {"scripts": {"test": "node -e \"process.exit(0)\""}}))
    return fe


def test_frontend_runner_detects_test_script(tmp_path):
    _make_frontend(tmp_path)
    expected = "cd frontend && npm run test" if shutil.which("npm") else ""
    assert frontend_test_command(tmp_path) == expected


def test_frontend_runner_vitest_dependency_without_script(tmp_path):
    fe = tmp_path / "frontend"
    fe.mkdir()
    (fe / "package.json").write_text(json.dumps(
        {"devDependencies": {"vitest": "^3.0.0"}}))
    expected = ("cd frontend && npm exec vitest run"
                if shutil.which("npm") else "")
    assert frontend_test_command(tmp_path) == expected


def test_frontend_runner_absent_or_unrelated(tmp_path):
    assert frontend_test_command(tmp_path) == ""
    _make_frontend(tmp_path)
    (tmp_path / "frontend" / "package.json").write_text('{"name": "x"}')
    assert frontend_test_command(tmp_path) == ""
    assert touches_frontend(["frontend/src/App.tsx"])
    assert not touches_frontend(["src/clams/x.py", "frontendx/y"])
    assert frontend_gate_commands(tmp_path, ["src/clams/x.py"]) == []


@needs_npm
def test_frontend_runner_gate_appends_suite_for_frontend_diff(tmp_path):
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
    path, _branch = wt.add("o/r", "t530", 1, "main")
    fe = _make_frontend(path)
    _git(path, "add", ".")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-m", "add frontend suite")
    ev = EvidenceGate(wt).run(
        path, {"run": ["true"], "writable": ["frontend/*"]}, "main")
    run_cmds = [str(c.get("cmd") or "") for c in ev["checks"]
                if c.get("check") == "run"]
    assert any("frontend" in c and "npm run test" in c for c in run_cmds), \
        run_cmds
    assert ev["passed"], ev["reason"]
