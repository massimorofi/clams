"""#529: the pre-gate semantics check fires for ANY behavior-semantics change.

scripts/pre-gate-semantics.sh used to trigger only on analysis-semantics
paths (src/clams/improvements/**). The generalization: any change to shipped
behavior (src/clams/**, config/agents/**, scripts/**) runs the relevant
existing scope/behavior suites early; docs/test-only/frontend changes stay
free. These tests drive the real script in synthetic repos with stub suites
via the PRE_GATE_* overrides.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pre-gate-semantics.sh"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True)


def _repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "scripts" / "pre-gate-semantics.sh")
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("x\n")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-m", "init")
    return repo


def _run(repo, **env):
    e = {k: v for k, v in os.environ.items()
         if k in ("PATH", "HOME", "LANG")}
    e["PRE_GATE_PYTHON"] = sys.executable
    e.update(env)
    return subprocess.run(["sh", str(repo / "scripts" / "pre-gate-semantics.sh")],
                          capture_output=True, text=True, env=e,
                          cwd=str(repo))


def _stub(repo, name, ok=True):
    body = "def test_ok():\n    assert True\n" if ok else \
           "def test_bad():\n    assert False\n"
    (repo / name).write_text(body)


def test_semantics_check_skips_on_docs_only(tmp_path):
    repo = _repo(tmp_path)
    (repo / "docs" / "b.md").write_text("new doc\n")
    r = _run(repo)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "unchanged; skipping" in r.stdout


def test_semantics_check_analysis_paths_run_analysis_suites(tmp_path):
    repo = _repo(tmp_path)
    _stub(repo, "stub_analysis.py")
    (repo / "src" / "clams" / "improvements").mkdir(parents=True)
    (repo / "src" / "clams" / "improvements" / "analysis.py").write_text("x = 1\n")
    r = _run(repo, PRE_GATE_ANALYSIS_SUITES="stub_analysis.py")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "analysis-semantics paths" in r.stdout
    assert "stub_analysis.py" in r.stdout


def test_semantics_check_behavior_paths_trigger_general_suites(tmp_path):
    """#529 core: a NON-analysis behavior change (executor code) now fires."""
    repo = _repo(tmp_path)
    _stub(repo, "stub_behavior.py")
    (repo / "src" / "clams" / "executor").mkdir(parents=True)
    (repo / "src" / "clams" / "executor" / "gate.py").write_text("y = 2\n")
    r = _run(repo, PRE_GATE_BEHAVIOR_SUITES="stub_behavior.py")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "behavior-semantics paths" in r.stdout
    assert "stub_behavior.py" in r.stdout


def test_semantics_check_executor_config_change_fires(tmp_path):
    repo = _repo(tmp_path)
    _stub(repo, "stub_cfg.py")
    (repo / "config" / "agents" / "executor").mkdir(parents=True)
    (repo / "config" / "agents" / "executor" / "config.yaml").write_text("a: 1\n")
    r = _run(repo, PRE_GATE_BEHAVIOR_SUITES="stub_cfg.py")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "behavior-semantics paths" in r.stdout


def test_semantics_check_failing_suite_aborts(tmp_path):
    repo = _repo(tmp_path)
    _stub(repo, "stub_fail.py", ok=False)
    (repo / "src" / "clams").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "clams" / "foo.py").write_text("z = 3\n")
    r = _run(repo, PRE_GATE_BEHAVIOR_SUITES="stub_fail.py")
    assert r.returncode != 0
    assert "FAIL" in r.stdout


def test_semantics_check_force_semantics_on_clean_tree(tmp_path):
    repo = _repo(tmp_path)
    _stub(repo, "stub_forced.py")
    r = _run(repo, PRE_GATE_FORCE_SEMANTICS="1",
             PRE_GATE_ANALYSIS_SUITES="stub_forced.py")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "forced by PRE_GATE_FORCE_SEMANTICS" in r.stdout
