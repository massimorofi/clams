"""#495: a harness kill (exit 137) is reported distinctly from test failures.

18dfc887 (#400) burned attempt 3 diagnosing an exit-137 suite run that was
neither a test failure nor an OOM. The gate now captures WHY the suite
process was SIGKILLed (timeout limit, OOM, bare external kill) and the
taxonomy classes the kill as an environment failure — never a code failure,
so it cannot consume executor attempts.
"""
from __future__ import annotations

import subprocess
import sys

import pytest

from clams import taxonomy
from clams.executor.evidence import GATE_ENV_ERROR_CODE, EvidenceGate, \
    gate_error_code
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
    path, _branch = wt.add("o/r", "t495", 1, "main")
    (path / "mod.py").write_text("x = 1\n")
    _git(path, "add", ".")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-m", "add mod")
    return wt, path


def test_exit_137_kill_reasons_are_distinct():
    assert taxonomy.classify_harness_kill(1) == ""
    assert taxonomy.classify_harness_kill(137).startswith("external kill")
    assert taxonomy.classify_harness_kill(
        137, "Out of memory: Killed process 42 (python)").startswith("oom")
    assert taxonomy.classify_harness_kill(
        137, "", timed_out=True).startswith("timeout limit")


def test_exit_137_is_environment_not_code():
    ev = {"passed": False,
          "checks": [{"check": "run", "ok": False, "exit": 137,
                      "harness_kill": True,
                      "kill_reason": "external kill: SIGKILL"}]}
    assert taxonomy.classify_gate_failure(ev) == taxonomy.FAILURE_ENVIRONMENT
    assert gate_error_code(ev) == GATE_ENV_ERROR_CODE


def test_exit_137_gate_end_to_end(wt_repo):
    """A suite that SIGKILLs itself: the gate records the kill distinctly —
    harness_kill flag, a reason, environment class — not a test failure."""
    wt, path = wt_repo
    kill = (f'"{sys.executable}" -c "import os,signal;'
            'os.kill(os.getpid(), signal.SIGKILL)"')
    ev = EvidenceGate(wt).run(path, {"run": [kill], "writable": ["*.py"]},
                              "main")
    run_check = next(c for c in ev["checks"] if c.get("check") == "run")
    assert run_check["exit"] == 137
    assert run_check["harness_kill"] is True
    assert run_check["kill_reason"]
    assert "kill" in run_check["detail"].lower()
    assert ev["passed"] is False
    assert ev["failure_class"] == taxonomy.FAILURE_ENVIRONMENT
    assert "harness kill" in ev["root_cause"]
