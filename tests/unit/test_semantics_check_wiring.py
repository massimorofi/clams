"""#529 wiring: the pre-gate semantics check runs inside the gate verdict path.

scripts/pre-gate-semantics.sh generalizes the trigger to any
behavior-semantics change, but nothing in the production path invoked it —
the generalization existed only as a tested island (the same failure mode
the #518/#523 wirings fixed for ``gate_env_setup``/``gate_baseline``).
EvidenceGate.run now calls ``clams.pre_gate_semantics.evaluate_pre_gate_semantics``
before the gate's run commands and records a ``semantics_check`` entry.
These tests pin the wiring:

  * a behavior-semantics change gets a semantics_check entry, ordered
    BEFORE the run commands (that is what "pre-gate" means);
  * a failing semantics suite fails the gate as a code failure;
  * a docs-only change records nothing — the verdict shape is unchanged;
  * a worktree without the script records nothing;
  * the script's machine-readable status contract (skipped/passed/failed)
    holds on every exit path;
  * a static pin keeps the call site from rotting back into dead code and
    keeps the trigger logic single-source (the gate must not inline a
    second copy of the script's path matching).
"""
from __future__ import annotations

import inspect
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from clams import pre_gate_semantics
from clams.executor import evidence as evidence_mod
from clams.executor.evidence import EvidenceGate
from clams.executor.worktree import WorktreeManager

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pre-gate-semantics.sh"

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


def _repo(tmp_path, *, with_script=True):
    ws = tmp_path / "repo"
    ws.mkdir(parents=True)
    if with_script:
        (ws / "scripts").mkdir(parents=True)
        shutil.copy(SCRIPT, ws / "scripts" / "pre-gate-semantics.sh")
    (ws / "docs").mkdir()
    (ws / "docs" / "a.md").write_text("x\n")
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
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


PASS_STUB = "def test_ok():\n    assert True\n"
FAIL_STUB = "def test_bad():\n    assert False\n"


@pytest.fixture()
def semantics_env(monkeypatch):
    """Point the script's suite list + interpreter at the synthetic repo."""
    monkeypatch.setenv("PRE_GATE_PYTHON", sys.executable)
    monkeypatch.setenv("PRE_GATE_BEHAVIOR_SUITES", "stub_behavior.py")


def _gate(tmp_path):
    return EvidenceGate(WorktreeManager(str(tmp_path / "workroot")))


def _entries(ev, name):
    return [c for c in ev["checks"] if c.get("check") == name]


def _run_gate(ws, base, tmp_path):
    return _gate(tmp_path).run(
        ws, {"run": ["true"], "writable": ["*"], "forbidden": []},
        base_ref=base)


def test_semantics_check_wiring_records_passing_suites(repo_task, tmp_path):
    ws, base = repo_task
    ev = _run_gate(ws, base, tmp_path)
    assert ev["passed"], ev["reason"]
    entries = _entries(ev, "semantics_check")
    assert len(entries) == 1, ev["checks"]
    entry = entries[0]
    assert entry["ok"] is True
    assert entry["suites_run"] == 1
    # "pre-gate" is load-bearing: the semantics entry precedes the run cmds
    names = [c.get("check") for c in ev["checks"]]
    assert names.index("semantics_check") < names.index("run")


def test_semantics_check_wiring_failing_suite_fails_gate(failing_task, tmp_path):
    ws, base = failing_task
    ev = _run_gate(ws, base, tmp_path)
    assert not ev["passed"]
    entries = _entries(ev, "semantics_check")
    assert len(entries) == 1
    assert entries[0]["ok"] is False
    assert entries[0]["exit"] != 0
    assert "stub_behavior.py" in (entries[0]["detail"]
                                  + entries[0].get("output_tail", ""))
    # a superseded-behavior failure is the work's fault, not the env's
    assert ev["failure_class"] == "code"
    rejections = [r for r in ev["rejections"]
                  if r["criterion"] == "semantics_check"]
    assert rejections and rejections[0]["expected"]


def test_semantics_check_wiring_skips_docs_only_change(docs_task, tmp_path):
    ws, base = docs_task
    ev = _run_gate(ws, base, tmp_path)
    assert ev["passed"], ev["reason"]
    assert not _entries(ev, "semantics_check"), (
        "a change set that touches no behavior-semantics path must not "
        "change the verdict shape")


def test_semantics_check_wiring_absent_script_records_nothing(tmp_path,
                                                             semantics_env):
    ws, base = _repo(tmp_path, with_script=False)
    _commit_task(ws, {"src/clams/gate.py": "x = 1\n"})
    ev = _run_gate(ws, base, tmp_path)
    assert ev["passed"], ev["reason"]
    assert not _entries(ev, "semantics_check")


def test_semantics_check_wiring_timeout_is_incomplete(tmp_path):
    # a hung suite must not hang the gate: bounded, inconclusive, not silent
    ws, _ = _repo(tmp_path)
    (ws / "scripts" / "pre-gate-semantics.sh").write_text(
        "#!/bin/sh\nsleep 30\n")
    entry = pre_gate_semantics.evaluate_pre_gate_semantics(ws, timeout=1)
    assert entry is not None
    assert entry["ok"] is False
    assert entry["incomplete"] is True


def test_semantics_check_script_status_contract(tmp_path):
    """The marker the gate parses: exactly one status= line on every path."""
    def run_script(repo, **env):
        e = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG")}
        e["PRE_GATE_PYTHON"] = sys.executable
        e.update(env)
        return subprocess.run(["sh", str(repo / "scripts"
                                             / "pre-gate-semantics.sh")],
                              capture_output=True, text=True, env=e,
                              cwd=str(repo))

    # skipped: docs-only change
    ws, base = _repo(tmp_path)
    (ws / "docs" / "b.md").write_text("new\n")
    r = run_script(ws, PRE_GATE_BASE_REF=base)
    assert r.returncode == 0 and "status=skipped" in r.stdout

    # passed: behavior change + passing stub, with the suite count
    ws2, base2 = _repo(tmp_path / "p")
    (ws2 / "stub_behavior.py").write_text(PASS_STUB)
    (ws2 / "src/clams/gate.py").parent.mkdir(parents=True, exist_ok=True)
    (ws2 / "src/clams/gate.py").write_text("x = 1\n")
    _git("add", ".", cwd=ws2)
    _git("commit", "-m", "task", cwd=ws2)
    r = run_script(ws2, PRE_GATE_BASE_REF=base2,
                   PRE_GATE_BEHAVIOR_SUITES="stub_behavior.py")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "status=passed" in r.stdout and "suites_run=1" in r.stdout

    # failed: failing suite still prints the marker before exiting non-zero
    ws3, base3 = _repo(tmp_path / "f")
    (ws3 / "stub_behavior.py").write_text(FAIL_STUB)
    (ws3 / "src/clams/gate.py").parent.mkdir(parents=True, exist_ok=True)
    (ws3 / "src/clams/gate.py").write_text("y = 2\n")
    _git("add", ".", cwd=ws3)
    _git("commit", "-m", "task", cwd=ws3)
    r = run_script(ws3, PRE_GATE_BASE_REF=base3,
                   PRE_GATE_BEHAVIOR_SUITES="stub_behavior.py")
    assert r.returncode != 0
    assert "status=failed" in r.stdout


def test_semantics_check_wiring_static_pin():
    """The call site is the wiring: if evidence.py stops calling the helper,
    #529 silently regresses to a tested island. And the trigger logic stays
    single-source — the gate must not inline a second copy of the script's
    path matching (same rule as the taxonomy single-source pin)."""
    src = inspect.getsource(evidence_mod)
    assert "evaluate_pre_gate_semantics(" in src, (
        "EvidenceGate.run must call the pre-gate semantics check")
    assert "semantics_check" in src
    helper = inspect.getsource(pre_gate_semantics)
    assert "pre-gate-semantics.sh" in helper, (
        "the helper must invoke the script — the single source of the "
        "trigger logic")
    assert "config/agents/" not in src, (
        "the behavior-semantics path matching must not be duplicated in "
        "the gate module")


# --- fixtures (declared after helpers they use) -----------------------------

@pytest.fixture()
def repo_task(tmp_path, semantics_env):
    ws, base = _repo(tmp_path)
    _commit_task(ws, {"src/clams/gate.py": "x = 1\n",
                      "stub_behavior.py": PASS_STUB})
    return ws, base


@pytest.fixture()
def failing_task(tmp_path, semantics_env):
    ws, base = _repo(tmp_path)
    _commit_task(ws, {"src/clams/gate.py": "x = 1\n",
                      "stub_behavior.py": FAIL_STUB})
    return ws, base


@pytest.fixture()
def docs_task(tmp_path, semantics_env):
    ws, base = _repo(tmp_path)
    _commit_task(ws, {"docs/b.md": "new doc\n"})
    return ws, base
