"""#516: env failures never surface as task failures — end to end.

Each child of the env-failure epic shipped only a per-module unit test; this
suite injects the representative env failures through the shared taxonomy
and the real gate, asserting the epic-level invariant: a future change
cannot reintroduce masquerading in one module without failing here.

Representative failures: provider budget limit with retryable:false (#409),
undetectable test runner (#412), branch-added manifest not installed (#415),
engine/transport drop (#424), plus the gate's own env paths (missing tool
exit 127, harness kill exit 137).
"""
from __future__ import annotations

import subprocess
import sys

import pytest

from clams import gate_env_setup as ges
from clams import taxonomy
from clams.executor.evidence import GATE_ENV_ERROR_CODE, EvidenceGate, \
    gate_error_code
from clams.executor.worktree import WorktreeManager
from clams.postmortem import report as postmortem_report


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
    path, _branch = wt.add("o/r", "t516", 1, "main")
    (path / "mod.py").write_text("x = 1\n")
    _git(path, "add", ".")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-m", "add mod")
    return wt, path


def _assert_infra_end_to_end(error_code: str, message: str = ""):
    """An env failure must classify infra at dispatch AND in reporting."""
    assert taxonomy.is_infra_failure(error_code=error_code, message=message)
    f = taxonomy.classify_postmortem_failure(
        {"task_id": "t", "error_code": error_code, "message": message,
         "failure_class": "exec"})
    assert f["category"] == "infra"
    assert f["finding_type"] == "infra_failure"


def test_env_failure_not_task_provider_budget_limit():
    r = taxonomy.classify_provider_error(code="budget_limit",
                                         message="usage limit exceeded",
                                         retryable=False)
    assert r["infra"] is True and r["retryable"] is False
    _assert_infra_end_to_end(r["error_code"])


def test_env_failure_not_task_undetectable_test_runner(tmp_path):
    result = ges.setup_gate_environment(tmp_path)
    assert result["detected"] is False
    mode = taxonomy.match_failure_mode(undetected=not result["detected"])
    assert mode is not None
    assert mode.name == "gate_command_undetected"
    assert mode.failure_class == taxonomy.FAILURE_ENVIRONMENT


def test_env_failure_not_task_branch_manifest_not_installed(tmp_path):
    (tmp_path / "package.json").write_text('{"scripts": {"test": "t"}}')
    result = ges.setup_gate_environment(
        tmp_path, changed_files=[("package.json", "added")],
        execute=True, run_cmd=lambda cmd, cwd: 1)
    assert result["install_failures"]
    mode = taxonomy.match_failure_mode(install_failed=True)
    assert mode.name == "dependency_install"
    assert mode.failure_class == taxonomy.FAILURE_ENVIRONMENT


def test_env_failure_not_task_engine_transport_drop():
    _assert_infra_end_to_end("", "engine crashed mid-run")
    _assert_infra_end_to_end("", "ECONNRESET socket hang up")
    _assert_infra_end_to_end("", "connection timed out after 30s")


def test_env_failure_not_task_gate_missing_tool_is_environment(wt_repo):
    wt, path = wt_repo
    ev = EvidenceGate(wt).run(
        path, {"run": ["definitely-not-a-tool-xyz"], "writable": ["*.py"]},
        "main")
    assert ev["failure_class"] == taxonomy.FAILURE_ENVIRONMENT
    assert gate_error_code(ev) == GATE_ENV_ERROR_CODE


def test_env_failure_not_task_gate_harness_kill_is_environment(wt_repo):
    wt, path = wt_repo
    kill = (f'"{sys.executable}" -c "import os,signal;'
            'os.kill(os.getpid(), signal.SIGKILL)"')
    ev = EvidenceGate(wt).run(path, {"run": [kill], "writable": ["*.py"]},
                              "main")
    assert ev["failure_class"] == taxonomy.FAILURE_ENVIRONMENT
    assert gate_error_code(ev) == GATE_ENV_ERROR_CODE


def test_env_failure_not_task_postmortem_shares_the_taxonomy():
    """The reporting path classifies through the same module (#517)."""
    assert postmortem_report.taxonomy is taxonomy
