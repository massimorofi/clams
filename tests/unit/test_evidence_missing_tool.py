"""Missing-tool handling in the evidence gate (claudio-vscode #1).

The agent container had npm; the gate container did not. Every gate attempt
died on `npm: not found` (exit 127) and the workflow burned its full
attempt+replan budget on an environment gap, not on bad work. The gate now
recognises the pattern, installs allowlisted tools itself (the executor
container is root with network by design — isolation buys the freedom to
install whatever a repo needs), and tags anything else `missing_tool` so the
runner fails the task fast instead of repeating a check that can only repeat.
"""
from __future__ import annotations

import os
import subprocess

import pytest

from clams.db.repo_attempts import classify_failure
from clams.executor import evidence as evidence_mod
from clams.executor.evidence import EvidenceGate, _missing_tool_name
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
    """Base commit + one task commit touching only *.py, so the only failing
    check in these tests is the run command under test."""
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


def _brief(cmd):
    return {"run": [cmd], "writable": ["*.py"], "forbidden": []}


def _gate():
    return EvidenceGate(WorktreeManager("/tmp/unused-in-this-test"))


def _run_entry(ev):
    return next(c for c in ev["checks"] if c.get("check") == "run")


def test_missing_tool_name_parses_shell_errors():
    assert _missing_tool_name("/bin/sh: 1: npm: not found") == "npm"
    assert _missing_tool_name("bash: rg: command not found") == "rg"
    assert _missing_tool_name("bash: my-tool.v2+: command not found") == "my-tool.v2+"
    assert _missing_tool_name("all 116 tests passed") == ""
    assert _missing_tool_name("") == ""
    assert _missing_tool_name(None) == ""


def test_missing_tool_name_takes_last_shell_error():
    """Informational 'X: not found' echoes must not shadow the real one:
    the shell's own error for the failing command is the last such line."""
    out = ("ccache: not found\n"
           "./scripts/verify.sh: 4: yarn: not found\n")
    assert _missing_tool_name(out) == "yarn"
    # mid-sentence mentions that don't end the line are not shell errors
    assert _missing_tool_name("error: log said 'foo: not found' earlier") == ""


def test_gate_installs_second_missing_tool_after_rerun(repo, monkeypatch):
    """`npm ci && rg ...` with both absent: the rerun's 127 names a different
    tool than the first pass. The gate must re-parse and install that one
    too, not tag the already-installed first tool."""
    ws, base_sha = repo
    seq = iter([
        (127, "/bin/sh: 1: npm: not found", ""),
        (127, "/bin/sh: 1: rg: not found", ""),
        (0, "done\n", ""),
    ])
    monkeypatch.setattr(EvidenceGate, "_exec",
                        lambda self, cmd, wt: next(seq))
    installed = []
    monkeypatch.setattr(evidence_mod, "_apt_install",
                        lambda pkgs: installed.append(pkgs) or True)
    ev = _gate().run(ws, _brief("npm ci && rg -q x f"), base_ref=base_sha)
    assert installed == [("nodejs", "npm"), ("ripgrep",)]
    entry = _run_entry(ev)
    assert entry["auto_installed"] == "npm,rg"
    assert entry["ok"] is True and "missing_tool" not in entry
    assert ev["passed"] is True


def test_failed_install_memoized_across_checks(repo, monkeypatch):
    """A dead mirror must cost one apt attempt per tool per task, not one
    per check — each attempt is minutes of single-capacity runner stall."""
    ws, base_sha = repo
    monkeypatch.setattr(
        EvidenceGate, "_exec",
        lambda self, cmd, wt: (127, "/bin/sh: 1: jq: not found", ""))
    calls = []
    monkeypatch.setattr(evidence_mod, "_apt_install",
                        lambda pkgs: calls.append(pkgs) or False)
    brief = {"run": ["jq --version", "jq --version"],
             "writable": ["*.py"], "forbidden": []}
    ev = _gate().run(ws, brief, base_ref=base_sha)
    assert len(calls) == 1
    entries = [c for c in ev["checks"] if c.get("check") == "run"]
    assert len(entries) == 2
    assert all(e["missing_tool"] == "jq" for e in entries)


def test_gate_tags_absent_tool(repo):
    """A real missing binary outside the allowlist: exit 127 is recorded as
    `missing_tool`, so the runner can classify it config-class and stop."""
    ws, base_sha = repo
    ev = _gate().run(ws, _brief("definitely-missing-tool-xyz --version"),
                     base_ref=base_sha)
    assert ev["passed"] is False
    entry = _run_entry(ev)
    assert entry["ok"] is False
    assert entry["exit"] == 127
    assert entry["missing_tool"] == "definitely-missing-tool-xyz"
    assert "auto_installed" not in entry


def test_gate_auto_installs_allowlisted_tool_then_reruns(repo, monkeypatch):
    """First pass says `jq: not found`; the gate installs it (stubbed here)
    and reruns the check, which now passes — the task is not punished for the
    environment gap."""
    ws, base_sha = repo
    state = {"first": True}

    def fake_exec(self, cmd, worktree):
        if state["first"]:
            state["first"] = False
            return 127, "/bin/sh: 1: jq: not found", ""
        return 0, "jq-1.7\n", ""

    installed = []
    monkeypatch.setattr(EvidenceGate, "_exec", fake_exec)
    monkeypatch.setattr(evidence_mod, "_apt_install",
                        lambda pkgs: installed.append(pkgs) or True)
    ev = _gate().run(ws, _brief("jq --version"), base_ref=base_sha)
    assert installed == [("jq",)]
    entry = _run_entry(ev)
    assert entry["auto_installed"] == "jq"
    assert entry["ok"] is True
    assert "missing_tool" not in entry
    assert ev["passed"] is True


def test_gate_tags_tool_when_install_fails(repo, monkeypatch):
    """Allowlisted but uninstallable (no network, apt broken): still tagged
    `missing_tool` — the fast-fail path, not a silent exit-127 retry ladder."""
    ws, base_sha = repo

    def fake_exec(self, cmd, worktree):
        return 127, "/bin/sh: 1: jq: not found", ""

    monkeypatch.setattr(EvidenceGate, "_exec", fake_exec)
    monkeypatch.setattr(evidence_mod, "_apt_install", lambda pkgs: False)
    ev = _gate().run(ws, _brief("jq --version"), base_ref=base_sha)
    assert ev["passed"] is False
    entry = _run_entry(ev)
    assert entry["missing_tool"] == "jq"
    assert entry["ok"] is False


def test_gate_does_not_retry_install_per_command(repo, monkeypatch):
    """Two checks needing the same tool: apt runs once, the second check is
    still tagged (the rerun already happened for the first one)."""
    ws, base_sha = repo

    def fake_exec(self, cmd, worktree):
        return 127, "/bin/sh: 1: jq: not found", ""

    calls = []
    monkeypatch.setattr(EvidenceGate, "_exec", fake_exec)
    monkeypatch.setattr(evidence_mod, "_apt_install",
                        lambda pkgs: calls.append(pkgs) or True)
    brief = {"run": ["jq --version", "jq --version"],
             "writable": ["*.py"], "forbidden": []}
    ev = _gate().run(ws, brief, base_ref=base_sha)
    entries = [c for c in ev["checks"] if c.get("check") == "run"]
    assert len(calls) == 1
    # first check: installed + reran (still 127 in this stub) -> tagged too
    assert entries[0]["auto_installed"] == "jq"
    assert entries[0]["missing_tool"] == "jq"
    assert "auto_installed" not in entries[1]
    assert entries[1]["missing_tool"] == "jq"


def test_missing_tool_is_config_class():
    """gate:missing_tool skips the attempt ladder — retrying cannot fix an
    absent binary (18 wasted attempts on claudio-vscode #1)."""
    assert classify_failure("failed", False, "gate:missing_tool") == "config"
    assert classify_failure("failed", False, "gate:check_failed") == "gate"
